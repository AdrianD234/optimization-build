"""E97, tier 1: decide the largest projects first, with a MIP in which only they are integer. One core, idle priority.

    python benchmarks/experiments/core_first.py <name> --scenarios s1500_P50,cfadsds_P95__<layers> [--k 16]
           [--seconds 40] [--enc pulse] [--dir layers] [--cuts 5] [--dives 20]

The sixteen largest projects carry most of the programme's spend, and the schedules LNS cannot leave (E94) differ from
the good ones mostly in where a few of them sit. In the core MIP only the k largest projects are integer; the others may
be split over start years, as in the LP. Its dual bound holds for the full model (it is a relaxation), and each of its
solutions is a complete pattern of large projects with a price for the rest. A pattern becomes a schedule by an LP dive
with the large projects fixed. Compared with the solver's own dives (`--dives n`, one after the other).

`search <name> --from <screen>/<label>[,...] [--kick 3] [--seconds 40]` starts the core search (capopt.core, P19) from
the large projects of a stored run's schedule.

Printed: ratios only. Details: private/cpo/results/<name>/ (gitignored).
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
sys.path.insert(0, str(Path(__file__).resolve().parent))


def core_mip(model, big: list[int], seconds: float, seed: int = 0, gap: float = 1e-4):
    """[(seconds, core objective, {project: start})], and the bound over time as [(seconds, bound)]."""
    from capopt import parallel as P

    keep = [i for i in big for i in model.start_cols[i]]
    b, own = model.builder, list(model.builder.integer)
    b.integer = [False] * len(own)
    for i in keep:
        b.integer[i] = own[i]
    try:
        h = P._highs(model, [], False, seconds, seed, gap)
    finally:
        b.integer = own
    t0, found, bounds = time.time(), [], []

    def on_improve(e):
        x = np.asarray(e.data_out.mip_solution)
        st = model.starts_from_solution(x)
        found.append((time.time() - t0, model.user(e.data_out.objective_function_value), {p: int(st[p]) for p in big}))

    def on_log(e):
        v = model.user(e.data_out.mip_dual_bound)
        if np.isfinite(v) and (not bounds or v > bounds[-1][1]):
            bounds.append((time.time() - t0, v))

    h.cbMipImprovingSolution.subscribe(on_improve)
    h.cbMipInterrupt.subscribe(on_log)
    h.run()
    bounds.append((time.time() - t0, model.user(h.getInfo().mip_dual_bound)))
    return found, bounds, h.modelStatusToString(h.getModelStatus())


def finish(twin, pattern: dict[int, int], width: int):
    """The schedule an LP dive makes of a pattern."""
    from capopt import parallel as P
    from capopt.dive import lp_dive
    from capopt.evaluate import objective

    b, own = twin.builder, list(twin.builder.ub)
    try:
        for p, s in pattern.items():
            for o, c in zip(twin.options[p], twin.start_cols[p]):
                if int(o) != s:
                    b.ub[c] = 0.0
        st, lps = lp_dive(twin, P._highs(twin, [], True, np.inf), width)
    finally:
        b.ub = own
    return (objective(twin.inst, st) if st is not None else np.inf), st, lps


def search_main() -> None:
    """core_first.py search <name> --from <results json>[,...]: from the pattern of each stored schedule."""
    from lp_dive import _arg, _idle

    from capopt import instance as I
    from capopt import parallel as P
    from capopt.core import Pattern, core_search, largest
    from capopt.formulation import last_year_model
    from capopt.layers import mir_loop

    _idle()
    name, k, seconds, seed = sys.argv[2], int(_arg("--k", "16")), float(_arg("--seconds", "40")), int(_arg("--seed", "0"))
    out = CPO / "results" / name
    out.mkdir(parents=True, exist_ok=True)
    twin = None
    for f in _arg("--from", "").split(","):
        run = json.loads((CPO / "results" / f"{f}.json").read_text(encoding="utf-8"))
        if twin is None:
            inst = I.load(run["instance"])
            twin = last_year_model(inst, inst.min_last_year(), "pulse", "cumulative")
            root, _ = mir_loop(twin, 5 if inst.layers is not None else 0)
            big = largest(twin, k)
        st = run["starts"]
        st = [int(st[i]) for i in inst.ids] if isinstance(st, dict) else [int(s) for s in st]

        def off(v: float, root: float = root[-1]) -> str:
            return f"{100 * (v - root) / abs(root):.3f}%"

        trail, t0 = [], time.time()

        def optimum(v: float, pattern: dict, trail: list = trail, t0: float = t0) -> dict:
            if not trail or v < trail[-1][1]:
                trail.append((time.time() - t0, v, pattern))
            return trail[-1][2]

        lp = Pattern(twin, P._highs(twin, [], True, np.inf), big)
        first, _, _ = core_search(lp, {p: st[p] for p in big}, np.random.default_rng(seed), 0.0)
        v, pat, optima = core_search(lp, {p: st[p] for p in big}, np.random.default_rng(seed), seconds,
                                     kick=int(_arg("--kick", "3")), optimum=optimum)
        best = min((finish(twin, pat, w) for w in (1, 4)), key=lambda r: r[0])
        print(f"{f}: schedule {off(run['objective'])}, its pattern {off(first)} -> {off(v)}, {optima} local optima, "
              f"{lp.lps} LPs; schedule from it {off(best[0])}", flush=True)
        print("   " + ", ".join(f"{off(b)} at {a:.1f}s" for a, b, _ in trail), flush=True)
        print("   from " + " ".join(str(st[p]) for p in big) + "\n   to   " + " ".join(str(pat[p]) for p in big), flush=True)


def main() -> None:
    if sys.argv[1] == "search":
        return search_main()
    from lp_dive import _arg, _idle

    from capopt import instance as I
    from capopt import parallel as P
    from capopt.dive import dive_plan, lp_dive
    from capopt.evaluate import objective
    from capopt.formulation import last_year_model
    from capopt.layers import mir_loop, rows_for

    _idle()
    name, k, seconds = sys.argv[1], int(_arg("--k", "16")), float(_arg("--seconds", "40"))
    enc, cuts, n_dives = _arg("--enc", "pulse"), int(_arg("--cuts", "5")), int(_arg("--dives", "0"))
    folder, out = _arg("--dir", ""), CPO / "results" / name
    out.mkdir(parents=True, exist_ok=True)
    for sc in _arg("--scenarios", "").split(","):
        inst = I.load(str(CPO / "instances" / folder / f"CPO233_{sc}.json"))
        L = inst.min_last_year()
        twin = last_year_model(inst, L, "pulse", "cumulative")
        root, rows = mir_loop(twin, cuts if inst.layers is not None else 0)
        model = twin
        if enc != "pulse":
            model = last_year_model(inst, L, enc, "cumulative")
            for row in rows_for(model, twin, rows):
                model.builder.row(*row)
        root = root[-1]

        def off(v: float, root: float = root) -> str:
            return f"{100 * (v - root) / abs(root):.3f}%"

        spend = [float(s.sum()) for s in inst.spend]
        big = sorted(range(inst.n), key=lambda p: -spend[p])[:k]
        print(f"== {sc.split('__')[0]} k={k} ({sum(spend[p] for p in big) / sum(spend):.0%} of the spend), {enc}", flush=True)
        found, bounds, status = core_mip(model, big, seconds)
        print(f"   core MIP: {status}; bound above the root LP: "
              + ", ".join(f"{off(v)} at {t:.0f}s" for t, v in bounds[:: max(1, len(bounds) // 6)] + bounds[-1:]), flush=True)
        done = []
        for t, v, pat in found[-5:]:
            t0 = time.time()
            tried = [finish(twin, pat, w) for w in (1, 4)]
            best = min(tried, key=lambda r: r[0])
            done.append({"at": t, "core": v, "schedule": best[0], "seconds": time.time() - t0,
                         "starts": None if best[1] is None else [int(s) for s in best[1]]})
            print(f"   pattern at {t:.1f}s: core {off(v)}, schedules {', '.join(off(r[0]) for r in tried)} "
                  f"({time.time() - t0:.1f}s)", flush=True)
        dives = []
        if n_dives:
            h, best, t0 = P._highs(twin, [], True, np.inf), np.inf, time.time()
            for w, d in dive_plan(n_dives):
                st, _ = lp_dive(twin, h, w, d, lambda b, best=best: b >= best)
                best = min(best, objective(inst, st) if st is not None else np.inf)
                dives.append((time.time() - t0, best))
            print(f"   {n_dives} dives: best {off(best)} in {dives[-1][0]:.1f}s", flush=True)
        (out / f"{sc}_k{k}_{enc}.json").write_text(json.dumps(
            {"root": root, "bounds": bounds, "found": [(t, v) for t, v, _ in found], "schedules": done, "dives": dives}),
            encoding="utf-8")


if __name__ == "__main__":
    main()
