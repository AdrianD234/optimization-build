"""E98: can the pulse LP tree alone prove the optimum of the main last year, given the best known schedule?

    python benchmarks/experiments/proof_tree.py <name> --scenarios s2000_P50high,s2000_P50 [--gaps 1e-3,1e-4,1e-5]
           [--k 4] [--seconds 120] [--workers 20]

In the solves for the optimum (E93) the leaves are HiGHS MIPs on the step model; the last few run for minutes on one
core each while the other tree workers idle. `solver.settle_last_years` (R6) keeps every worker busy on one tree of warm
pulse LPs. Here it gets the main last year itself, with the cutoff at the best known objective less the gap. It needs
`--workers` free cores to mean anything as a wall time.

Printed: aggregates. Details: private/cpo/results/<name>/ (gitignored).
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CPO = Path(os.environ.get("CAPOPT_CPO", ROOT / "private" / "cpo"))


def _arg(flag: str, default: str) -> str:
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else default


def best_known(sc: str) -> float:
    vals = []
    for f in (CPO / "results").glob(f"e9*/{sc}__*.json"):
        run = json.loads(f.read_text(encoding="utf-8"))
        vals += [float(run[key]) for key in ("objective", "reference_objective") if run.get(key) is not None]
    return min(vals)


def main() -> None:
    from capopt import instance as I
    from capopt.solver import lp_bound, settle_last_years

    name, k, seconds, workers = sys.argv[1], int(_arg("--k", "4")), float(_arg("--seconds", "120")), int(_arg("--workers", "20"))
    out = CPO / "results" / name
    out.mkdir(parents=True, exist_ok=True)
    print("| Scenario | Root LP below the best | Gap | Bound reached below the best | Seconds | Log |\n|---|---|---|---|---|---|")
    for sc in _arg("--scenarios", "").split(","):
        path = CPO / "instances" / f"CPO233_{sc}.json"
        inst = I.load(str(path))
        L, best = inst.min_last_year(), best_known(sc)
        root, rows = lp_bound(inst, L), []
        for gap in [float(g) for g in _arg("--gaps", "1e-3,1e-4,1e-5").split(",")]:
            lp, log, t0 = {L: root}, [], time.time()
            settle_last_years(str(path), lp, best - gap * abs(best), "cumulative", k, seconds, workers, log, spread=workers)
            took = time.time() - t0
            rows.append({"gap": gap, "bound": lp[L], "seconds": took, "log": log})
            print(f"| {sc} | {100 * (best - root) / abs(best):.3f}% | {gap:g} | {100 * (best - lp[L]) / abs(best):.4f}% | "
                  f"{took:.1f} | {log[0]} |", flush=True)
        (out / f"{sc}.json").write_text(json.dumps({"best": best, "root": root, "k": k, "rows": rows}), encoding="utf-8")


if __name__ == "__main__":
    main()
