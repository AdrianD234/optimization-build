"""R6 (E89): how long it takes to rule out the last years that remain when the main one is solved.

    python benchmarks/experiments/year_trees.py <name> --scenarios s1500_P50,cfadsds_P95high [--k 4] [--seconds 30]
           [--workers 20] [--off 0.6]

After the main last year L is solved, every other last year whose root LP bound is not within the target gap of the
incumbent needs a proof. This script hands them to `solver.settle_last_years`, against an incumbent `--off` times the
gap worse than the stored reference (0.6-0.7 is where the presets tend to stop). It needs `--workers` free cores to mean
anything as a wall time. Reported per scenario and gap: the years left, how many are settled, and the seconds.

(The first version gave each year one core; its one-core numbers are in EXPERIMENTS.md, E89.)

Writes private/cpo/results/<name>/<scenario>.json (real data, gitignored); the printed table is aggregates.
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


def main() -> None:
    from capopt import instance as I
    from capopt.evaluate import evaluate
    from capopt.solver import _warm_starts, screen_last_years, settle_last_years

    name, off, seconds = sys.argv[1], float(_arg("--off", "0.6")), float(_arg("--seconds", "30"))
    k, workers = int(_arg("--k", "4")), int(_arg("--workers", "20"))
    out = CPO / "results" / name
    out.mkdir(parents=True, exist_ok=True)
    print(f"incumbent {off:g} x the gap off the reference; at most {seconds:g} s; {workers} workers, k = {k}\n")
    print("| Scenario | Gap | Years left | Settled | Seconds | Log |")
    print("|---|---|---|---|---|---|")
    for sc in _arg("--scenarios", "").split(","):
        path = CPO / "instances" / f"CPO233_{sc}.json"
        inst = I.load(str(path))
        ref = json.loads((CPO / "solutions" / f"CPO233_{sc}_cpo_reference.json").read_text(encoding="utf-8"))
        ev = evaluate(inst, _warm_starts(inst, ref["starts"]))
        r, main_year = float(ev["objective"]), inst.min_last_year()
        root = screen_last_years(inst, [L for L in range(inst.T) if L > main_year])
        rows = []
        for gap in (0.01, 0.005):
            v = r + off * gap * abs(r)
            cut = v - gap * abs(v)
            lp, log = {L: b for L, b in root.items() if b < cut}, []
            years, t0 = len(lp), time.time()
            settle_last_years(str(path), lp, cut, "cumulative", k, seconds, workers, log)
            took = time.time() - t0
            rows.append({"gap": gap, "k": k, "cutoff": cut, "years": years, "bounds": {str(L): b for L, b in lp.items()},
                         "seconds": took, "log": log})
            print(f"| {sc} | {gap:.1%} | {years} | {sum(b >= cut for b in lp.values())} | {took:.1f} | "
                  f"{log[0] if log else ''} |", flush=True)
        (out / f"{sc}.json").write_text(json.dumps({"off": off, "main": main_year, "rows": rows}), encoding="utf-8")


if __name__ == "__main__":
    main()
