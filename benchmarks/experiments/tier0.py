"""Grand plan, tiers 0 and 1: tests on stored traces and instance data (one process, one thread, any machine load).

    python benchmarks/experiments/tier0.py p2 <campaign> [<campaign> ...] [--top 45] [--window 5]
    python benchmarks/experiments/tier0.py d2 [--scenarios s2000_P50,cfadsds_P95]
    python benchmarks/experiments/tier0.py d2tree [--scenarios cfadsds_P95] [--leaves 24,60,120]
    python benchmarks/experiments/tier0.py d2leaf [--scenarios cfadsds_P95] [--hard 4] [--nodes 3000] [--marks 1,300,1000]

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
    conflicting starts of three projects that no single year explains (each pair is witnessed, but never all three
    in the same year): those would give a clique cut that no row implies. It then counts the pair and triangle cuts
    that the root LP's solution violates, since only those could tighten the bound.
d2tree (tier 1, LPs only): the same cuts added to the root, checked against the stored schedules, and the bound of the
    strong-branching LP tree with and without them. Shadow mode: nothing here enters the solver.
d2leaf (tier 1, one thread): the weakest leaves of today's tree solved by HiGHS as step MIPs with and without the cut
    rows, to a node limit with the reference objective as cutoff: the bound reached at fixed node counts.

All read private/cpo (real data, gitignored) and print aggregates.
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


def _conflicts(sc: str):
    """The pulse model of the smallest last year, and per project pair the (option, option, year) conflicts."""
    from capopt import instance as I
    from capopt.formulation import last_year_model

    inst = I.load(CPO / "instances" / f"CPO233_{sc}.json")
    L = inst.min_last_year()
    model = last_year_model(inst, L, "pulse", "cumulative")
    T = L + 1
    cumF = np.cumsum(inst.F.astype(float))[:T]
    cum = []  # cum[p][j, t]: project p's spend up to year t when it starts at its j-th option of this model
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
    dead = sum(int((e > slack + tol).any(axis=1).sum()) for e in extra)  # options no schedule can use
    over: dict[tuple[int, int], np.ndarray] = {}
    total_pairs = 0
    for p in range(inst.n):
        for q in range(p + 1, inst.n):
            total_pairs += len(extra[p]) * len(extra[q])
            if (extra[p].max(axis=0) + extra[q].max(axis=0) <= slack + tol).all():
                continue  # even their costliest options fit together in every year
            o = extra[p][:, None, :] + extra[q][None, :, :] > slack + tol
            if o.any():
                over[(p, q)] = o
    nbrs: dict[int, set[int]] = defaultdict(set)
    for p, q in over:
        nbrs[p].add(q)
    return inst, model, over, nbrs, dead, total_pairs


def _triangles(over, nbrs):
    """(a, b, c, hit, one_year) per project triple with all three pairs in conflict somewhere: hit[j, k, m] marks one
    option each, pairwise in conflict; one_year marks those a single year (one funding row) explains."""
    for (a, b), o_ab in over.items():
        for c in sorted(nbrs[a] & nbrs[b]):
            o_ac, o_bc = over[(a, c)], over[(b, c)]
            hit = o_ab.any(2)[:, :, None] & o_ac.any(2)[:, None, :] & o_bc.any(2)[None, :, :]
            if hit.any():
                yield a, b, c, hit, (o_ab[:, :, None, :] & o_ac[:, None, :, :] & o_bc[None, :, :, :]).any(axis=3)


def violated_cuts(model, over, nbrs, x: np.ndarray) -> list[list[int]]:
    """Column sets of the conflict cuts (sum of the columns <= 1) that the LP point x violates."""
    cols, cuts = model.start_cols, []
    for (p, q), o in over.items():
        v = x[cols[p]][:, None] + x[cols[q]][None, :] - 1.0
        cuts += [[cols[p][j], cols[q][k]] for j, k in zip(*np.nonzero(o.any(2) & (v > 1e-6)))]
    for a, b, c, hit, _ in _triangles(over, nbrs):
        v = x[cols[a]][:, None, None] + x[cols[b]][None, :, None] + x[cols[c]][None, None, :] - 1.0
        cuts += [[cols[a][j], cols[b][k], cols[c][m]] for j, k, m in zip(*np.nonzero(hit & (v > 1e-6)))]
    return cuts


def d2(scenarios: list[str]) -> str:
    from capopt.parallel import _highs

    out = ["Pairs of starts that cannot both be chosen (single-year funding conflicts, exact with non-negative spend), "
           "triangles of pairwise conflicts that no single year explains, and how many of those cuts the root LP violates.",
           "", "| Scenario | Last year | Start options | Options no schedule can use | Conflicting pairs of options | "
           "Of all pairs | Project pairs involved | Triangles beyond one row | Cuts the root LP violates |",
           "|" + "---|" * 9]
    for sc in scenarios:
        inst, model, over, nbrs, dead, total_pairs = _conflicts(sc)
        pairs = sum(int(o.any(axis=2).sum()) for o in over.values())
        tri = sum(int((hit & ~one).sum()) for _, _, _, hit, one in _triangles(over, nbrs))
        h = _highs(model, [], True, np.inf)
        h.run()
        cuts = violated_cuts(model, over, nbrs, np.asarray(h.getSolution().col_value))
        out.append(f"| {sc} | {model.L} | {sum(len(o) for o in model.options)} | {dead} | {pairs} | "
                   f"{pairs / max(1, total_pairs):.4%} | {len(over)} | {tri} | {len(cuts)} |")
    return "\n".join(out)


def _root_cuts(model, over, nbrs) -> tuple[list[list[int]], float, float]:
    """Separate the conflict cuts at the root LP until none is violated: the cuts, and the LP bound before and after."""
    from capopt.parallel import _highs

    h = _highs(model, [], True, np.inf)
    h.run()
    z0 = model.user(h.getInfo().objective_function_value)
    cuts: list[list[int]] = []
    for _ in range(20):
        new = violated_cuts(model, over, nbrs, np.asarray(h.getSolution().col_value))
        if not new:
            break
        for c in new:
            h.addRow(-np.inf, 1.0, len(c), np.array(c, dtype=np.int32), np.ones(len(c)))
        cuts += new
        h.run()
    return cuts, z0, model.user(h.getInfo().objective_function_value)


def d2tree(scenarios: list[str], sizes: list[int]) -> str:
    """Do the conflict cuts move the bound? Separate them at the root LP until none is violated, check them against
    every stored schedule that lies in this model, then grow the strong-branching LP tree (4 candidates) with and
    without the cut rows and compare the global bound (the worst leaf) as a distance below the reference."""
    import time

    from capopt.formulation import last_year_model
    from capopt.parallel import ramp_up

    out = ["| Scenario | Cuts | Stored schedules checked / violating | Root gap | with cuts | "
           + " | ".join(f"{n} leaves | with cuts" for n in sizes) + " | LP seconds without / with |",
           "|" + "---|" * (6 + 2 * len(sizes))]
    for sc in scenarios:
        inst, model, over, nbrs, _, _ = _conflicts(sc)
        ref = float(json.loads((CPO / "solutions" / f"CPO233_{sc}_cpo_reference.json").read_text(encoding="utf-8"))
                    ["evaluator_objective"])
        gap = lambda v: (ref - v) / abs(ref)  # noqa: E731
        cuts, z0, z1 = _root_cuts(model, over, nbrs)
        col_of = {(p, int(o)): c for p, (opts, cs) in enumerate(zip(model.options, model.start_cols)) for o, c in zip(opts, cs)}
        checked = bad = 0
        for tf in (CPO / "results").glob(f"*/*{sc}__*.trace.jsonl"):
            for line in tf.read_text(encoding="utf-8").splitlines():
                if '"starts"' not in line:
                    continue
                st = json.loads(line)["starts"]
                if len(st) != inst.n or any((p, int(v)) not in col_of for p, v in enumerate(st)):
                    continue  # a schedule that ends after this last year is not in this model
                chosen = {col_of[(p, int(v))] for p, v in enumerate(st)}
                checked += 1
                bad += any(sum(int(c) in chosen for c in cut) > 1 for cut in cuts)
        cells, secs = [], [0.0, 0.0]
        for n in sizes:
            for k, with_cuts in enumerate((False, True)):
                m = last_year_model(inst, model.L, "pulse", "cumulative")
                for c in cuts if with_cuts else []:
                    m.builder.row(-1e300, 1.0, [int(v) for v in c], [1.0] * len(c))
                c0 = time.process_time()
                leaves, _ = ramp_up(m, n, np.inf, 4)
                secs[k] += time.process_time() - c0
                cells.append(f"{gap(leaves[0].bound):.4%}")
        out.append(f"| {sc} | {len(cuts)} | {checked} / {bad} | {gap(z0):.4%} | {gap(z1):.4%} | " + " | ".join(cells)
                   + f" | {secs[0]:.0f} / {secs[1]:.0f} |")
    return "\n".join(out)


def d2leaf(scenarios: list[str], hard: int, nodes: int, marks: list[int]) -> str:
    """Does HiGHS find the conflicts by itself? Today's 24-leaf tree, its `hard` weakest leaves, each solved as the
    step MIP the solver would run (one thread, the reference objective as cutoff, a node limit), with and without the
    cut rows. Reports the leaf's bound as a distance below the reference at fixed node counts: work, not time."""
    import time

    from capopt.formulation import last_year_model
    from capopt.parallel import _highs, ramp_up

    out = ["| Scenario | Leaf | LP bound | " + " | ".join(f"{m} nodes | with cuts" for m in marks)
           + " | Nodes at the end | with cuts | Simplex iterations | with cuts | CPU s | with cuts |",
           "|" + "---|" * (9 + 2 * len(marks))]
    for sc in scenarios:
        inst, model, over, nbrs, _, _ = _conflicts(sc)
        ref = float(json.loads((CPO / "solutions" / f"CPO233_{sc}_cpo_reference.json").read_text(encoding="utf-8"))
                    ["evaluator_objective"])
        gap = lambda v: (ref - v) / abs(ref)  # noqa: E731
        cuts, _, z1 = _root_cuts(model, over, nbrs)
        where = {c: (p, j) for p, cs in enumerate(model.start_cols) for j, c in enumerate(cs)}
        steps = [last_year_model(inst, model.L, "step", "cumulative") for _ in range(2)]
        assert all((a == b).all() for a, b in zip(model.options, steps[1].options))
        for cut in cuts:  # pulse x_j = z_j - z_(j-1) in the step form; the last z is the constant 1
            coef: dict[int, float] = defaultdict(float)
            rhs = 1.0
            for p, j in (where[int(c)] for c in cut):
                zs = steps[1].start_cols[p]
                if j < len(zs):
                    coef[zs[j]] += 1.0
                else:
                    rhs -= 1.0
                if j >= 1:
                    coef[zs[j - 1]] -= 1.0
            steps[1].builder.row(-1e300, rhs, list(coef), list(coef.values()))
        h = _highs(steps[1], [], True, np.inf)
        h.run()
        zs1 = steps[1].user(h.getInfo().objective_function_value)
        assert abs(zs1 - z1) <= 1e-9 * abs(z1), (zs1, z1)  # the rows say the same thing in both encodings
        leaves, _ = ramp_up(model, 24, np.inf, 4)
        for i, leaf in enumerate(leaves[:hard]):
            cells = []
            for m in steps:
                h = _highs(m, leaf.splits, False, np.inf, 0, 1e-9)
                h.setOptionValue("objective_bound", m.solver_units(ref))
                h.setOptionValue("mip_max_nodes", int(nodes))
                seen: dict[int, float] = {}

                def tick(e, m=m, seen=seen):
                    n = int(e.data_out.mip_node_count)
                    for mark in marks:
                        if n >= mark and mark not in seen:
                            seen[mark] = m.user(e.data_out.mip_dual_bound)

                h.cbMipInterrupt.subscribe(tick)
                c0 = time.process_time()
                h.run()
                info = h.getInfo()
                end = m.user(info.mip_dual_bound)
                done = h.modelStatusToString(h.getModelStatus()) in ("Infeasible", "Optimal") or end >= ref
                cells.append(([("closed" if done else "-") if mk not in seen else f"{gap(seen[mk]):.4%}" for mk in marks],
                              f"{int(info.mip_node_count)}" + (" (closed)" if done else f", {gap(end):.4%}"),
                              f"{int(info.simplex_iteration_count)}", f"{time.process_time() - c0:.0f}"))
            a, b = cells
            out.append(f"| {sc} | {i + 1} | {gap(leaf.bound):.4%} | " + " | ".join(f"{x} | {y}" for x, y in zip(a[0], b[0]))
                       + f" | {a[1]} | {b[1]} | {a[2]} | {b[2]} | {a[3]} | {b[3]} |")
            print(out[-1], file=sys.stderr, flush=True)
    return "\n".join(out)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    names = [a for a in sys.argv[2:] if not a.startswith("--") and a not in (_arg("--top", ""), _arg("--window", ""),
                                                                           _arg("--scenarios", ""), _arg("--leaves", ""))]
    if cmd == "p2":
        print(p2(names, int(_arg("--top", "45")), int(_arg("--window", "5"))))
    elif cmd == "d2":
        print(d2(_arg("--scenarios", "s2000_P50").split(",")))
    elif cmd == "d2tree":
        print(d2tree(_arg("--scenarios", "cfadsds_P95").split(","), [int(n) for n in _arg("--leaves", "24,60,120").split(",")]))
    elif cmd == "d2leaf":
        print(d2leaf(_arg("--scenarios", "cfadsds_P95").split(","), int(_arg("--hard", "4")), int(_arg("--nodes", "3000")),
                     [int(n) for n in _arg("--marks", "1,300,1000").split(",")]))
    else:
        print(__doc__)
