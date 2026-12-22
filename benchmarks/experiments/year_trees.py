"""R6 (E89), tier 1: how much work it takes to rule out the last years that remain when the main one is solved.

    python benchmarks/experiments/year_trees.py <name> --scenarios s1500_P50,cfadsds_P95high [--k 1,4] [--seconds 20]

After the main last year L is solved, every other last year whose root LP bound is not within the target gap of the
incumbent needs a proof. The solver makes them one after the other, each with its own worker pool. This script runs
`solver.year_tree` for each of them, one after the other on one core, against an incumbent `--off` times the gap worse
than the stored reference (0.6 is where the presets tend to stop). Reported per scenario and gap: the years left, how
many the tree settles, and the CPU seconds in total and for the slowest year. With a core per year, the slowest year is
what a solve would wait for.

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
    from capopt.solver import _warm_starts, screen_last_years, year_tree

    name, off, seconds = sys.argv[1], float(_arg("--off", "0.6")), float(_arg("--seconds", "20"))
    out = CPO / "results" / name
    out.mkdir(parents=True, exist_ok=True)
    print(f"incumbent {off:g} x the gap off the reference; at most {seconds:g} s per year\n")
    print("| Scenario | Gap | Years left | k | Settled | CPU s all | CPU s slowest | Bound still short by (worst) |")
    print("|---|---|---|---|---|---|---|---|")
    for sc in _arg("--scenarios", "").split(","):
        path = CPO / "instances" / f"CPO233_{sc}.json"
        inst = I.load(str(path))
        ref = json.loads((CPO / "solutions" / f"CPO233_{sc}_cpo_reference.json").read_text(encoding="utf-8"))
        ev = evaluate(inst, _warm_starts(inst, ref["starts"]))
        r, main_year = float(ev["objective"]), inst.min_last_year()
        lp = screen_last_years(inst, [L for L in range(inst.T) if L > main_year])
        rows = []
        for gap in (0.01, 0.005):
            v = r + off * gap * abs(r)
            cut = v - gap * abs(v)
            years = sorted((L for L in lp if lp[L] < cut), key=lambda L: lp[L])
            for k in [int(x) for x in _arg("--k", "1,4").split(",")] if years else []:
                res = []
                for L in years:
                    c0 = time.process_time()
                    bound, closed, nodes = year_tree(str(path), L, "cumulative", cut, k, seconds)
                    res.append({"L": L, "root": lp[L], "bound": bound, "closed": closed, "open": nodes,
                                "cpu": time.process_time() - c0})
                rows.append({"gap": gap, "k": k, "cutoff": cut, "years": res})
                short = max([(cut - y["bound"]) / abs(r) for y in res if not y["closed"]], default=0.0)
                print(f"| {sc} | {gap:.1%} | {len(years)} | {k} | {sum(y['closed'] for y in res)} | "
                      f"{sum(y['cpu'] for y in res):.1f} | {max(y['cpu'] for y in res):.1f} | {short:.3%} |", flush=True)
            if not years:
                print(f"| {sc} | {gap:.1%} | 0 | | | | | |", flush=True)
        (out / f"{sc}.json").write_text(json.dumps({"off": off, "main": main_year, "rows": rows}), encoding="utf-8")


if __name__ == "__main__":
    main()
