"""E73, tier 1: the LP work of the strong-branching ramp-up, on one core (no pool, no quiet machine needed).

    python benchmarks/experiments/ramp_lp.py run <name> --scenarios s2000_P50,cfadsds_P95 [--leaves 24] [--k 4]
    python benchmarks/experiments/ramp_lp.py table <name>

The ramp-up of a cold preset solve grows a best-first LP tree to 24 leaves with 4 strong-branching candidates per
node: 184 child LPs. They are solved on the model the leaves use, the step encoding, which has one row per start
option. This script replays that tree serially and counts LPs, simplex iterations and CPU seconds for four ways of
solving the same LPs:

    step/last     today: the step model; each LP starts from whatever basis the solver holds (the last LP it solved)
    step/parent   the step model; each child LP starts from its parent's optimal basis
    pulse/last    the pulse twin (capopt.parallel.pulse_twin, `solve(tree_pulse=True)`): same relaxation, ~300 rows
    pulse/parent  both

The measure is CPU time of this process (`time.process_time`) and iteration counts, so a busy machine only adds noise
of the cache-contention kind. The leaves' bounds are stored so the trees can be compared: with the same basis rule
the two encodings should grow the same tree. `parent` is not in the solver yet; it is measured here to rank it.

`run` writes private/cpo/results/<name>/<scenario>.json (real data, gitignored); `table` prints the aggregate.
"""
from __future__ import annotations

import heapq
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CPO = Path(os.environ.get("CAPOPT_CPO", ROOT / "private" / "cpo"))
MODES = [("step", "last"), ("step", "parent"), ("pulse", "last"), ("pulse", "parent")]


def _arg(flag: str, default: str) -> str:
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else default


def ramp(model, basis_rule: str, k: int, n_leaves: int) -> dict:
    """A serial best-first strong-branching ramp-up with its LP work counted (the rules of parallel.ramp_up)."""
    import highspy
    import numpy as np

    from capopt import parallel as P

    h = P._highs(model, [], True, np.inf)
    st = {"lps": 0, "iterations": 0, "cpu": 0.0}

    def lp(splits, basis):
        bc = P.split_bounds(model, splits)
        if bc is None:
            return None, None
        cols, lbs, ubs = bc
        idx = np.array(cols, dtype=np.int32)
        if cols:
            h.changeColsBounds(len(cols), idx, np.array(lbs), np.array(ubs))
        if basis is not None:
            h.setBasis(basis)
        c0 = time.process_time()
        h.run()
        st["cpu"] += time.process_time() - c0
        st["lps"] += 1
        st["iterations"] += int(h.getInfo().simplex_iteration_count)
        out = (None, None)
        if h.getModelStatus() == highspy.HighsModelStatus.kOptimal:
            x = np.asarray(h.getSolution().col_value)
            cand = []
            for p, (opts, cs) in enumerate(zip(model.options, model.start_cols)):
                cum = np.cumsum(x[cs]) if model.encoding == "pulse" else x[cs]
                weight = float(model.inst.spend[p].sum())
                for j in range(len(cs) - (1 if model.encoding == "pulse" else 0)):
                    f = min(cum[j], 1.0 - cum[j])
                    if f > 1e-6:
                        cand.append((f * weight, p, int(opts[j])))
            cand.sort(reverse=True)
            node = P.Node(model.user(h.getInfo().objective_function_value), splits, cand[:32], len({c[1] for c in cand}))
            out = (node, h.getBasis())
        if cols:
            h.changeColsBounds(len(cols), idx, np.array([model.builder.lb[c] for c in cols]),
                               np.array([model.builder.ub[c] for c in cols]))
        return out

    root, root_basis = lp([], None)
    root_work = dict(st)
    st.update(lps=0, iterations=0, cpu=0.0)
    heap, bases = [root], {id(root): root_basis}
    while heap and len(heap) < n_leaves:
        node = heapq.heappop(heap)
        if not node.frac:
            break  # an LP-integral node: the real ramp-up keeps it as a leaf; these scenarios never get there
        start = bases.pop(id(node)) if basis_rule == "parent" else None
        tried = []
        for _, p, s in node.frac[:k]:
            tried.append((lp(node.splits + [(p, s, 0)], start), lp(node.splits + [(p, s, 1)], start)))
        kids = P._sb_pick(node, [(a[0], b[0]) for a, b in tried])
        for a, b in tried:
            if a[0] is kids[0] and b[0] is kids[1]:
                for child, basis in (a, b):
                    if child is not None:
                        heapq.heappush(heap, child)
                        bases[id(child)] = basis
                break
    return {"rows": len(model.builder.row_lo), "cols": len(model.builder.lb), "root_iterations": root_work["iterations"],
            "root_cpu": root_work["cpu"], "root_bound": root.bound, **st, "leaf_bounds": sorted(n.bound for n in heap)}


def run(name: str) -> None:
    for var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(var, "1")
    from capopt import instance as I
    from capopt.formulation import last_year_model
    from capopt.parallel import _lower_priority, pulse_twin

    _lower_priority()  # the machine is shared: CPU time is what is measured
    k, n_leaves = int(_arg("--k", "4")), int(_arg("--leaves", "24"))
    out = CPO / "results" / name
    out.mkdir(parents=True, exist_ok=True)
    for sc in _arg("--scenarios", "s2000_P50").split(","):
        f = out / f"{sc}.json"
        if f.exists():
            continue
        inst = I.load(CPO / "instances" / f"CPO233_{sc}.json")
        L = inst.min_last_year()
        rec = {"scenario": sc, "L": L, "k": k, "leaves": n_leaves, "modes": {}}
        for enc, rule in MODES:  # a fresh model each time: a model keeps a warm LP solver
            step = last_year_model(inst, L, "step", "cumulative")
            model = step if enc == "step" else pulse_twin(step, "cumulative")
            rec["modes"][f"{enc}/{rule}"] = ramp(model, rule, k, n_leaves)
        f.write_text(json.dumps(rec, indent=1), encoding="utf-8", newline="\n")
        print(sc, " ".join(f"{m}: {r['cpu']:.1f}s" for m, r in rec["modes"].items()), flush=True)


def table(name: str) -> str:
    import math

    recs = [json.loads(f.read_text(encoding="utf-8")) for f in sorted((CPO / "results" / name).glob("*.json"))]
    names = [f"{e}/{r}" for e, r in MODES]
    base = names[0]
    out = [f"Ramp-up LP work on one core ({recs[0]['leaves']} leaves, {recs[0]['k']} strong-branching candidates): CPU "
           "seconds of the child LPs, and (the ratio to today's)", "",
           "| Scenario | Rows step / pulse | LPs | " + " | ".join(names) + " | Same leaf bounds as today |",
           "|" + "---|" * (len(names) + 4)]
    ratios: dict[str, list[float]] = {n: [] for n in names}
    for r in recs:
        m = r["modes"]
        cells = []
        for n in names:
            ratios[n].append(m[n]["cpu"] / m[base]["cpu"])
            cells.append(f"{m[n]['cpu']:.1f}" + ("" if n == base else f" (x{m[n]['cpu'] / m[base]['cpu']:.2f})"))
        same = []
        for n in names[1:]:
            a, b = m[base]["leaf_bounds"], m[n]["leaf_bounds"]
            same.append(n if len(a) == len(b) and all(abs(x - y) <= 1e-7 * abs(x) for x, y in zip(a, b)) else "")
        out.append(f"| {r['scenario']} | {m[base]['rows']} / {m['pulse/last']['rows']} | {m[base]['lps']} | "
                   + " | ".join(cells) + f" | {', '.join(s for s in same if s) or 'none'} |")
    geo = [f"x{math.exp(sum(map(math.log, ratios[n])) / len(recs)):.2f}" for n in names]
    out.append(f"| **geometric mean of the ratios** ({len(recs)} scenarios) | | | " + " | ".join(geo) + " | |")
    its = [f"{sum(r['modes'][n]['iterations'] for r in recs) / sum(r['modes'][n]['lps'] for r in recs):.0f}" for n in names]
    out.append("| simplex iterations per LP (all scenarios) | | | " + " | ".join(its) + " | |")
    worst = max(abs(r["modes"][n]["root_bound"] - r["modes"][base]["root_bound"]) / abs(r["modes"][base]["root_bound"])
                for r in recs for n in names)
    return "\n".join(out) + f"\n\nLargest relative difference between root LP bounds across the four: {worst:.1e}."


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "run":
        run(sys.argv[2])
    elif cmd == "table":
        print(table(sys.argv[2]))
    else:
        print(__doc__)
