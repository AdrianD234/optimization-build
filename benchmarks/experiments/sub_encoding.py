"""Tier 1, one core: the same LNS sub-MIPs in the step and in the pulse encoding.

    python benchmarks/experiments/sub_encoding.py <scenario> [--limit 10] [--n 6]

The pulse form of the model makes the tree's LPs several times cheaper (E73). Does it do the same for the MIPs? The
step encoding was chosen for them in October on the 100-project pack instances (exp01) and never checked on the
233-project models. From the first stored schedule within 2% and within 0.5% of the reference (final presets, cold,
seed 0), `--n` neighbourhoods each (random subsets of 45 projects and time windows, alternating, the others fixed)
are solved by HiGHS in both encodings with the schedule as start and cutoff, as `_lns_task` does it, up to `--limit`
seconds. Printed per sub-MIP and in total: CPU seconds, nodes, and the gain in basis points of the reference objective
at the end and after 1 and 3 CPU-seconds (the solver's limit is 3 s).

Reads private/cpo (real data, gitignored) and prints aggregates in basis points.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
CPO = Path(os.environ.get("CAPOPT_CPO", ROOT / "private" / "cpo"))


def _arg(flag: str, default: str) -> str:
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else default


def main(sc: str, limit: float, n: int) -> None:
    for var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(var, "1")
    from capopt import instance as I
    from capopt import parallel as P
    from capopt.evaluate import objective
    from capopt.formulation import last_year_model

    P._lower_priority()
    inst = I.load(CPO / "instances" / f"CPO233_{sc}.json")
    ref = float(json.loads((CPO / "solutions" / f"CPO233_{sc}_cpo_reference.json").read_text(encoding="utf-8"))
                ["evaluator_objective"])
    L = inst.min_last_year()
    models = {e: last_year_model(inst, L, e, "cumulative") for e in ("step", "pulse")}
    opt_sets = [set(int(o) for o in opts) for opts in models["step"].options]
    lines = (CPO / "results" / "final_presets" / f"{sc}__p05__cold__seed0.trace.jsonl").read_text(encoding="utf-8")
    events = [e for e in map(json.loads, lines.splitlines()) if "starts" in e]
    rng = np.random.default_rng(7)
    total: dict[tuple[float, str], dict] = {}
    for level in (0.02, 0.005):
        hit = [e for e in events if (e["obj"] - ref) / abs(ref) <= level]
        if not hit:
            continue
        cur = np.asarray(hit[0]["starts"], dtype=np.int64)
        cur_val = objective(inst, cur)
        for i in range(n):
            free = np.zeros(inst.n, dtype=bool)
            if i % 2 == 0:
                free[rng.choice(inst.n, size=45, replace=False)] = True
            else:
                a = int(rng.integers(0, max(1, int(cur.max()) - 2)))
                free = (cur >= a) & (cur <= a + int(rng.integers(2, 6)))
                if free.sum() < 5 or free.sum() > 60:
                    idx = np.nonzero(free)[0] if free.sum() > 60 else np.arange(inst.n)
                    free = np.zeros(inst.n, dtype=bool)
                    free[rng.choice(idx, size=min(45, len(idx)), replace=False)] = True
            free = free | np.array([int(cur[q]) not in opt_sets[q] for q in range(inst.n)])
            splits = P._fix_others(cur, free)
            cells = []
            for enc, m in models.items():
                h = P._highs(m, splits, False, limit, 0, 1e-9)
                h.setOptionValue("objective_bound", m.solver_units(float(cur_val)))
                h.setSolution(P._vec_solution(m, cur))
                c0 = time.process_time()
                seen: list[tuple[float, float]] = []

                def on(e, m=m, seen=seen, c0=c0):
                    seen.append((time.process_time() - c0, m.user(e.data_out.objective_function_value)))

                h.cbMipImprovingSolution.subscribe(on)
                h.run()
                cpu = time.process_time() - c0
                status = h.modelStatusToString(h.getModelStatus())
                sol = h.getSolution()
                obj = objective(inst, m.starts_from_solution(np.asarray(sol.col_value))) if sol.value_valid else cur_val
                bp = lambda v: max(0.0, (cur_val - v) / abs(ref) * 1e4)  # noqa: E731
                by = lambda t: max([0.0] + [bp(o) for c, o in seen if c <= t])  # noqa: E731
                nodes = int(h.getInfo().mip_node_count)
                cells.append(f"{enc}: {status[:10]:10s} {cpu:5.1f} s {nodes:5d} nodes, gain {bp(obj):6.2f} "
                             f"(1 s {by(1.0):5.2f}, 3 s {by(3.0):5.2f})")
                d = total.setdefault((level, enc), {"n": 0, "solved": 0, "cpu": 0.0, "gain": 0.0, "g1": 0.0, "g3": 0.0})
                d["n"] += 1
                d["solved"] += status in ("Optimal", "Infeasible")
                d["cpu"] += cpu
                d["gain"] += bp(obj)
                d["g1"] += by(1.0)
                d["g3"] += by(3.0)
            print(f"{sc} {level:.1%} free {int(free.sum()):3d} | " + " | ".join(cells), flush=True)
    print("\n| Scenario | Schedule is off by | Encoding | Solved | CPU s | Gain, bp | by 1 s | by 3 s |\n|" + "---|" * 8)
    for (level, enc), d in total.items():
        print(f"| {sc} | {level:.1%} | {enc} | {d['solved']} of {d['n']} | {d['cpu']:.0f} | {d['gain']:.1f} | "
              f"{d['g1']:.1f} | {d['g3']:.1f} |")


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1].startswith("-"):
        print(__doc__)
    else:
        main(sys.argv[1], float(_arg("--limit", "10")), int(_arg("--n", "6")))
