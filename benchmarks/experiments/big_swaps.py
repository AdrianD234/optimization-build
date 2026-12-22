"""P16 (E91), tier 1: does exchanging two big projects lead out of a schedule on which LNS is stuck?

    python benchmarks/experiments/big_swaps.py <name> --start <screen>/<label>@<seconds> [--top 24] [--free 40]
           [--width 2] [--limit 2] [--pairs 150] [--helpers near|lp] [--only a,b]

The two stored s1750_P95 runs that got a certificate at 0.5% both made the same step where the others stalled: one of
the biggest projects moved 14 years later and another one 14 years earlier. LNS's big-project neighbourhood frees 1-3
of the top 10% by spend plus a random set, so it holds a given pair about once in 200 tries.

For pairs among the `--top` biggest projects (nearest in spend first), whose starts differ by more than --width years,
this solves one sub-MIP each on one core: each of the two must start within --width years of where the other one starts
now, --free other projects are free (drawn from those active in either project's years), and the rest are fixed. The
incumbent is the cutoff. With --helpers lp the free projects are those the LP relaxation moves furthest from their
present start (weighted by spend) once the exchange is imposed. --only: this pair of project indices, or `ranks:5,9`.
Printed: how many exchanges improve the schedule, their gains and CPU time, for this pass over
the pairs from the same schedule (no gains are applied).

Writes private/cpo/results/<name>/<scenario>.json (real data, gitignored).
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


def main() -> None:
    from capopt import instance as I
    from capopt.evaluate import objective
    from capopt.formulation import last_year_model
    from capopt.parallel import _fix_others, _highs, _lower_priority, _lp_solver, pulse_twin, split_bounds

    _lower_priority()
    path, at = _arg("--start", "").split("@")
    top, n_free, width = int(_arg("--top", "24")), int(_arg("--free", "40")), int(_arg("--width", "2"))
    limit, n_pairs = float(_arg("--limit", "2")), int(_arg("--pairs", "150"))
    run = json.loads((CPO / "results" / f"{path}.json").read_text(encoding="utf-8"))
    lines = (CPO / "results" / f"{path}.trace.jsonl").read_text(encoding="utf-8").splitlines()
    cur = np.array([e for e in map(json.loads, lines) if "obj" in e and e["t"] <= float(at)][-1]["starts"], dtype=np.int64)
    inst = I.load(run["instance"])
    model = last_year_model(inst, inst.min_last_year(), "step", "cumulative")
    val = float(objective(inst, cur))
    spend = np.array([float(s.sum()) for s in inst.spend])
    big = np.argsort(-spend)[:top]
    pairs = [(abs(np.log(spend[a] / spend[b])), int(a), int(b)) for i, a in enumerate(big) for b in big[i + 1:]
             if abs(int(cur[a]) - int(cur[b])) > width]
    only = _arg("--only", "")
    if only:
        i, j = (int(x) for x in only.replace("ranks:", "").split(","))
        i, j = (int(big[i - 1]), int(big[j - 1])) if only.startswith("ranks:") else (i, j)
        pairs = [(0.0, i, j)]
    twin = pulse_twin(model, "cumulative")

    def lp_mean(splits: list) -> tuple[float, np.ndarray] | None:
        """The LP bound and every project's mean start under `splits`, on the pulse model."""
        cols, lbs, ubs = split_bounds(twin, splits)
        h, idx = _lp_solver(twin), np.array(cols, dtype=np.int32)
        h.changeColsBounds(len(cols), idx, np.array(lbs), np.array(ubs))
        h.run()
        ok = h.modelStatusToString(h.getModelStatus()) == "Optimal"
        x, obj = np.asarray(h.getSolution().col_value), h.getInfo().objective_function_value
        h.changeColsBounds(len(cols), idx, np.array([twin.builder.lb[c] for c in cols]),
                           np.array([twin.builder.ub[c] for c in cols]))
        if not ok:
            return None
        return twin.user(obj), np.array([float(np.dot(x[cs], o)) for o, cs in zip(twin.options, twin.start_cols)])

    rng = np.random.default_rng(0)
    ends = cur + inst.last_nz
    rows = []
    for _, a, b in sorted(pairs)[:n_pairs]:
        c0 = time.process_time()
        swap = []
        for p, q in ((a, b), (b, a)):
            swap += [(p, int(cur[q]) + width, 0), (p, int(cur[q]) - width - 1, 1)]
        near = np.zeros(inst.n, dtype=bool)
        for p in (a, b):
            near |= (cur <= ends[p] + 1) & (ends >= cur[p] - 1)
        near[[a, b]] = False
        idx = np.nonzero(near)[0]
        free = np.zeros(inst.n, dtype=bool)
        bound = -np.inf
        if _arg("--helpers", "near") == "lp":
            got = lp_mean(swap) if split_bounds(twin, swap) is not None else None
            if got is None or got[0] >= val:
                rows.append({"a": a, "b": b, "gain": 0.0, "status": "LP", "cpu": time.process_time() - c0})
                continue
            bound, mean = got
            shift = np.abs(mean - cur) * np.sqrt(spend)
            shift[[a, b]] = 0.0
            free[np.argsort(-shift)[:n_free]] = True
        else:
            free[rng.choice(idx, size=min(n_free, len(idx)), replace=False)] = True
        free[[a, b]] = True
        splits = _fix_others(cur, free) + swap
        h = _highs(model, splits, False, limit, 0, 1e-4)
        gain, status = 0.0, "empty"
        if h is not None:
            h.setOptionValue("objective_bound", model.solver_units(val))
            h.run()
            status = h.modelStatusToString(h.getModelStatus())
            sol = h.getSolution()
            if sol.value_valid:
                new = float(objective(inst, model.starts_from_solution(np.asarray(sol.col_value))))
                gain = max(0.0, (val - new) / abs(val))
        rows.append({"a": a, "b": b, "gain": gain, "status": status, "bound": bound, "cpu": time.process_time() - c0})
    out = CPO / "results" / sys.argv[1]
    out.mkdir(parents=True, exist_ok=True)
    stem = path.split("/")[1]
    ref = run.get("reference_objective")
    how = _arg("--helpers", "near")
    (out / f"{stem}__{how}{n_free}_w{width}_l{limit:g}.json").write_text(json.dumps({"start": val, "rows": rows}),
                                                                         encoding="utf-8")
    g = sorted((r["gain"] for r in rows if r["gain"] > 1e-9), reverse=True)
    cpu = sum(r["cpu"] for r in rows)
    off = f"{(val - ref) / abs(ref):.2%} off" if ref else "?"
    print(f"{stem.split('__')[0]} ({off}), {how} {n_free}, width {width}: {len(g)} of {len(rows)} exchanges "
          f"improve; best "
          f"{', '.join(f'{100 * x:.3f}%' for x in g[:5])}; {cpu:.0f} CPU s, {cpu / max(1, len(rows)):.2f} s each, "
          f"{sum(r['status'] == 'Time limit reached' for r in rows)} ran out of time", flush=True)


if __name__ == "__main__":
    main()
