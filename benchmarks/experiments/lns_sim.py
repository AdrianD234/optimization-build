"""Grand plan, lane M: a one-core, virtual-time simulation of the parallel LNS (tier 1: no quiet machine needed).

    python benchmarks/experiments/lns_sim.py run <name> --scenarios s2000_P50,cfadsds_P50 --seeds 0,1
           --policies '{"base": {}, "sub": {"sub_gap": 0.2}, "cross": {"sub_gap": 0.2, "cross": 8}}'
           [--workers 12] [--horizon 30] [--target 0.005] [--jobs 3]
           [--start seed|dives|<level, e.g. 0.01>|run:<screen>/<label>@<seconds>]
    python benchmarks/experiments/lns_sim.py table <name> [--base base]

The real solver runs 12 LNS workers around one shared incumbent; what they find depends on who finishes first, so a
policy can only be timed with all cores on a quiet machine. Here the same sub-MIPs are solved one after another on
one core and each virtual worker gets its own clock: a sub-MIP that took d CPU-seconds occupies its worker for d
virtual seconds, and its result is applied to the shared incumbent at its virtual finish time, in finish order.
The outcome is the incumbent against virtual time, for `workers` workers, from one core at any machine load.

What it is good for: ranking LNS policies (stopping gap, crossover, merge, sizes) on the schedule race. What it leaves
out: the tree (no incumbents from leaves; the bound is fixed at what the presets' ramp-up reaches, 24 leaves with
4 strong-branching candidates, computed once per scenario and cached), memory-bandwidth contention between real
workers (sub-MIPs run 1.5-2x slower with 20 busy processes), and process start-up. The neighbourhood rules are a
copy of capopt.parallel._lns_task's and must be kept in step with it.

`run` writes private/cpo/results/lns_sim/<name>/<scenario>__<policy>__seed<k>.json; `table` prints medians over seeds
of the virtual seconds until the schedule is within 2%, 1% and 0.5% of the reference, per policy.
"""
from __future__ import annotations

import heapq
import json
import math
import os
import statistics
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
CPO = Path(os.environ.get("CAPOPT_CPO", ROOT / "private" / "cpo"))
SHIFT = 10.0


def _arg(flag: str, default: str) -> str:
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else default


def simulate(sc: str, policy: dict, seed: int = 0, workers: int = 12, horizon: float = 30.0, target: float = 5e-3,
             start: str = "seed") -> dict:
    """One simulated LNS race. policy: sub_gap (share, 0 = exact), cross (ring size, 0 = off), merge (bool),
    size0 (25, projects freed at the start), max_size (45),
    sub_limit (3.0 s), alns (True), big (True), score ("win" as the solver does it: a win scores 10
    however long it took; "rate": a neighbourhood kind is chosen in proportion to its recent gain per CPU-second),
    With start "dives" (P8; the schedules E79 stored, best first): dive_ring (n: the next n dives start in the crossover
    ring), islands (n) with island_s: until that virtual second worker w improves dive w mod n and only its group's
    schedule; the groups then join the best one, and their schedules enter the ring.
    sharpen (P15; False): each worker scales sub_gap by a factor of its own: halved when a sub-MIP ends at its
    stopping gap without an improvement, doubled (up to 1) when one improves.
    big_mult (3: the big-project neighbourhood's time limit as a multiple of sub_limit).
    restart (P11; "all" or "half", default off): when the search stalls, these workers start again from the quick
    schedule (as cold_seed does) and improve that one; the best schedule so far is kept, and everybody works on the
    second one once it is better. A stall: over the last restart_check (5) virtual seconds the schedule gained less
    than restart_share (0.1) of what it still lacks for the certificate. restart_at: restart at this second instead."""
    from capopt import instance as I
    from capopt.evaluate import evaluate, objective
    from capopt.formulation import last_year_model
    from capopt.heuristics.construct import quick_seed
    from capopt.parallel import _fix_others, _highs, _vec_solution, crossover_span, ramp_up, replay_moves

    stored = None
    if start.startswith("run:"):  # P15: go on from where a stored timed run stood at that second, schedule and bound
        path, at = start[4:].split("@")
        stored = json.loads((CPO / "results" / f"{path}.json").read_text(encoding="utf-8"))
        lines = (CPO / "results" / f"{path}.trace.jsonl").read_text(encoding="utf-8").splitlines()
        events_ = [e for e in map(json.loads, lines) if e["t"] <= float(at)]
        inst = I.load(stored["instance"])
        ref = float(stored.get("reference_objective") or stored["objective"])
    else:
        inst = I.load(CPO / "instances" / f"CPO233_{sc}.json")
        ref = json.loads((CPO / "solutions" / f"CPO233_{sc}_cpo_reference.json").read_text(encoding="utf-8"))
        ref = float(ref["evaluator_objective"])
    L = inst.min_last_year()
    model = last_year_model(inst, L, "step", "cumulative")
    cache = CPO / "results" / "lns_sim" / "_bounds" / f"{sc}.json"
    if stored is not None:
        bound = max([e["bound"] for e in events_ if "bound" in e], default=stored["dual_bound"])
    elif cache.exists():
        bound = json.loads(cache.read_text(encoding="utf-8"))["bound"]
    else:  # the bound the presets' ramp-up reaches (serial here: a few seconds, once per scenario)
        bound = ramp_up(last_year_model(inst, L, "step", "cumulative"), 24, np.inf, 4)[0][0].bound
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"bound": bound, "L": L, "leaves": 24, "sb_candidates": 4}), encoding="utf-8")
    dives: list[np.ndarray] = []
    if stored is not None:
        inc = np.array([e for e in events_ if "obj" in e][-1]["starts"], dtype=np.int64)
    elif start == "seed":
        inc = quick_seed(inst, L)
    elif start == "dives":
        rec = json.loads((CPO / "results" / "e79_dive" / f"{sc}.json").read_text(encoding="utf-8"))
        ok = sorted((d for d in rec["dives"] if d["feasible"]), key=lambda d: d["objective"])
        dives = [np.array(d["starts"], dtype=np.int64) for d in ok]
        inc = dives[0]
    else:  # a stored cold trace's first incumbent within this distance of the reference
        lines = (CPO / "results" / "final_presets" / f"{sc}__p05__cold__seed0.trace.jsonl").read_text().splitlines()
        objs = [e for e in map(json.loads, lines) if "obj" in e]
        inc = np.array(next((e for e in objs if (e["obj"] - ref) / abs(ref) <= float(start)), objs[-1])["starts"])
    inc_val = objective(inst, inc)
    sub_gap, ring_size = float(policy.get("sub_gap", 0.0)), int(policy.get("cross", 0))
    merge, max_size = bool(policy.get("merge", False)), int(policy.get("max_size", 45))
    sub_limit, alns, big = float(policy.get("sub_limit", 3.0)), bool(policy.get("alns", True)), bool(policy.get("big", True))
    by_rate = policy.get("score", "win") == "rate"
    big_mult = float(policy.get("big_mult", 3.0))  # the big-project neighbourhood's time limit, in sub_limits
    opt_sets = [set(int(x) for x in o) for o in model.options]
    big_ids = np.argsort([-float(sp.sum()) for sp in inst.spend])[:max(5, inst.n // 10)]
    base_kinds = 4 if inst.penalised else 3
    n_kinds = base_kinds + big + (ring_size > 0)
    cross_kind = n_kinds - 1 if ring_size > 0 else -1
    ring: list[np.ndarray] = []  # newest last
    if dives and ring_size:  # best dive newest: the crossover adds partners newest first
        ring = dives[1:1 + int(policy.get("dive_ring", 0))][::-1][-ring_size:]
    islands, island_s = min(len(dives), int(policy.get("islands", 0))), float(policy.get("island_s", 0.0))
    own = [[d, objective(inst, d)] for d in dives[:islands]]  # each group's schedule and its value
    W = [{"rng": np.random.default_rng(1000 + w + 7919 * seed), "size": min(int(policy.get("size0", 25)), max_size),
          "weights": np.ones(n_kinds),
          "pending": None, "tries": 0, "sharp": 1.0, "gain": np.zeros(n_kinds), "secs": np.zeros(n_kinds),
          "seen": np.zeros(n_kinds, dtype=bool)} for w in range(workers)]
    restart, restart_at = str(policy.get("restart", "")), policy.get("restart_at")
    check, share = float(policy.get("restart_check", 5.0)), float(policy.get("restart_share", 0.1))
    second: dict | None = None  # P11: the restarted search's schedule, its value and its own crossover ring
    restarted = joined = None  # when the second search began, and when it overtook
    second_trace: list[tuple[float, float]] = []
    trace = [(0.0, inc_val)]
    stats = {"tries": 0, "wins": 0, "late": 0, "merged": 0, "lost": 0, "cpu": 0.0,
             "kinds": [[0, 0, 0.0, 0.0] for _ in range(n_kinds)]}  # tries, wins, CPU s, own gain in basis points
    events = [(0.0, w) for w in range(workers)]
    heapq.heapify(events)
    done_at = None
    while events:
        t, w = heapq.heappop(events)
        me = W[w]
        if me["pending"] is not None:  # this worker's sub-MIP finishes now: apply it to the incumbent of this moment
            st, obj, cur, cur_val, kind, status, secs, on = me["pending"]
            me["pending"] = None
            won = st is not None and obj < cur_val - 1e-9 * abs(cur_val)
            if won and on is not None and on is second:
                stats["wins"] += 1
                if ring_size:
                    on["ring"] = (on["ring"] + [st])[-ring_size:]
                if on["val"] < cur_val:
                    stats["late"] += 1
                    if merge:
                        both = replay_moves(cur, st, on["starts"])
                        both_val = objective(inst, both)
                        if both_val < min(obj, on["val"]):
                            st, obj = both, both_val
                            stats["merged"] += 1
                    stats["lost"] += obj >= on["val"]
                if obj < on["val"]:
                    on["starts"], on["val"] = st, obj
                    on["trace"].append((round(t, 3), (obj - ref) / abs(ref)))
                if obj < inc_val:  # it overtook: one search again
                    inc, inc_val = st, obj
                    trace.append((t, obj))
                    ring, second, joined = on["ring"], None, t
            elif won:
                stats["wins"] += 1
                if ring_size:
                    ring.append(st)
                    del ring[:-ring_size]
                if own and obj < own[w % islands][1]:
                    own[w % islands] = [st, obj]
                if inc_val < cur_val and not (own and t < island_s):
                    stats["late"] += 1
                    if merge:
                        both = replay_moves(cur, st, inc)
                        both_val = objective(inst, both)
                        if both_val < min(obj, inc_val):
                            st, obj = both, both_val
                            stats["merged"] += 1
                    stats["lost"] += obj >= inc_val
                if obj < inc_val:
                    inc, inc_val = st, obj
                    trace.append((t, obj))
            k = stats["kinds"][kind]
            gain = (cur_val - obj) / abs(ref) * 1e4 if won else 0.0  # against the schedule the sub-MIP started from
            k[0] += 1; k[1] += won; k[2] += secs; k[3] += gain
            if by_rate:  # recent gain per CPU-second, relative to the best kind; an untried kind keeps weight 1
                first = not me["seen"][kind]
                me["gain"][kind] = gain if first else 0.8 * me["gain"][kind] + 0.2 * gain
                me["secs"][kind] = secs if first else 0.8 * me["secs"][kind] + 0.2 * secs
                me["seen"][kind] = True
                rate = me["gain"] / np.maximum(me["secs"], 1e-3)
                top = float(rate[me["seen"]].max())
                me["weights"] = np.where(me["seen"], np.maximum(0.05, rate / top) if top > 0 else 1.0, 1.0)
            else:
                score = 10.0 if won else (1.0 if status == "Optimal" else 0.0)
                me["weights"][kind] = max(0.2, 0.8 * me["weights"][kind] + 0.2 * score)
            if policy.get("sharpen"):
                me["sharp"] = min(1.0, 2 * me["sharp"]) if won else me["sharp"] * (0.5 if status == "Optimal" else 1.0)
            if kind != cross_kind:
                me["size"] = min(max_size, me["size"] + 2) if status == "Optimal" else max(12, me["size"] - 3)
        if done_at is None and inc_val - bound <= target * abs(inc_val):
            done_at = t
        if t >= horizon or done_at is not None:
            continue
        if own and t >= island_s:  # the groups join
            if ring_size:
                ring = (ring + [st for st, _ in sorted(own, key=lambda o: -o[1])])[-ring_size:]
            own = []
        if restart and restarted is None:
            before = next(v for s, v in reversed(trace) if s <= max(0.0, t - check))
            left = inc_val - bound - target * abs(inc_val)
            if (t >= float(restart_at)) if restart_at is not None else (t >= check and before - inc_val < share * left):
                fresh = quick_seed(inst, L)
                second = {"starts": fresh, "val": objective(inst, fresh), "ring": [], "trace": []}
                restarted, second_trace = t, second["trace"]
        rng, size, cur, cur_val = me["rng"], me["size"], inc.copy(), inc_val
        on = second if second is not None and (restart == "all" or w % 2) else None
        if on is not None:
            cur, cur_val = on["starts"].copy(), on["val"]
        partners = on["ring"] if on is not None else ring
        if own:
            cur, cur_val = own[w % islands][0].copy(), own[w % islands][1]
        kind = int(rng.choice(n_kinds, p=me["weights"] / me["weights"].sum())) if alns else int(rng.integers(n_kinds))
        limit, span = sub_limit, None
        if kind == cross_kind:
            span = crossover_span(cur, np.array(partners[::-1])) if partners else None
            if span is None:
                kind = 1
        if span is not None:
            free = span[1] > span[0]
        elif kind == base_kinds and big:
            free = np.zeros(inst.n, dtype=bool)
            free[rng.choice(inst.n, size=min(size, inst.n), replace=False)] = True
            free[rng.choice(big_ids, size=int(rng.integers(1, 4)), replace=False)] = True
            limit = big_mult * sub_limit
        elif kind == 3:
            ev = evaluate(inst, cur)
            closing = np.asarray(ev["closing_balance_units"][:ev["last_build_year_index"]], dtype=float)
            excess = np.maximum(0.0, closing - inst.base_frac * np.maximum(0.0, inst.F[:len(closing)]))
            p = excess + 1e-9 * closing.max(initial=1.0) + 1e-12
            a = int(rng.choice(len(p), p=p / p.sum())) if len(p) else 0
            r = int(rng.integers(1, 4))
            free = (cur <= a + r) & (cur + inst.last_nz >= a - r)
        elif kind == 0:
            a = int(rng.integers(0, max(1, int(cur.max()) - 2)))
            free = (cur >= a) & (cur <= a + int(rng.integers(2, 6)))
        elif kind == 1:
            free = np.zeros(inst.n, dtype=bool)
            free[rng.choice(inst.n, size=min(size, inst.n), replace=False)] = True
        else:
            a = int(rng.integers(0, int(cur.max()) + 1))
            free = (cur <= a + 2) & (cur + inst.last_nz >= a)
        if kind not in (base_kinds, cross_kind) and (free.sum() < 5 or free.sum() > size + 15):
            idx = np.nonzero(free)[0] if free.sum() > size + 15 else np.arange(inst.n)
            free = np.zeros(inst.n, dtype=bool)
            free[rng.choice(idx, size=min(size, len(idx)), replace=False)] = True
        free = free | np.array([int(cur[q]) not in opt_sets[q] for q in range(inst.n)])
        stop_gap = 1e-9
        if sub_gap > 0:
            stop_gap = max(1e-9, sub_gap * me["sharp"] * ((cur_val - bound) / abs(cur_val) - target))
        splits = _fix_others(cur, free)
        if span is not None:
            for q in np.nonzero(span[1] > span[0])[0]:
                splits += [(int(q), int(span[1][q]), 0), (int(q), int(span[0][q]) - 1, 1)]
        me["tries"] += 1
        stats["tries"] += 1
        c0 = time.process_time()
        h = _highs(model, splits, False, limit, int(1000 + w + 7919 * seed + me["tries"]), stop_gap)
        st, obj, status = None, np.inf, "contradiction"
        if h is not None:
            h.setOptionValue("objective_bound", model.solver_units(float(cur_val)))
            h.setSolution(_vec_solution(model, cur))
            h.run()
            status = h.modelStatusToString(h.getModelStatus())
            sol = h.getSolution()
            if sol.value_valid:
                st = model.starts_from_solution(np.asarray(sol.col_value))
                obj = objective(inst, st)
        secs = time.process_time() - c0
        stats["cpu"] += secs
        me["pending"] = (st, obj, cur, cur_val, kind, status, secs, on)
        heapq.heappush(events, (t + max(secs, 1e-3), w))
    rel = lambda v: (v - ref) / abs(ref)  # noqa: E731
    reach = {str(q): next((round(t, 2) for t, v in trace if rel(v) <= q), None) for q in (0.05, 0.02, 0.01, 0.005, 0.003)}
    return {"scenario": sc, "seed": seed, "policy": policy, "workers": workers, "horizon": horizon, "target": target,
            "start": start, "start_gap": rel(trace[0][1]), "bound_gap": (ref - bound) / abs(ref),
            "seconds_to_target": done_at, "final_gap_to_reference": rel(inc_val),
            "final_gap_to_bound": (inc_val - bound) / abs(inc_val), "reach": reach, "stats": stats,
            "restarted": restarted, "overtook": joined, "second_trace": second_trace,
            "trace": [(round(t, 3), rel(v)) for t, v in trace]}


def _one(job: tuple) -> str:
    name, sc, pname, policy, seed, kw = job
    out = CPO / "results" / "lns_sim" / name
    out.mkdir(parents=True, exist_ok=True)
    f = out / f"{sc}__{pname}__seed{seed}.json"
    if not f.exists():
        from capopt.parallel import _lower_priority
        _lower_priority()  # the machine is shared: CPU time is what is measured, so being preempted costs nothing
        try:
            rec = simulate(sc, policy, seed, **kw)
        except MemoryError:  # the shared machine ran out of commit memory: leave this race for a rerun
            return f"{f.stem}: out of memory, skipped"
        f.write_text(json.dumps(dict(rec, label=f.stem), indent=1, default=float), encoding="utf-8")
    return f.stem


def run(name: str) -> None:
    policies = json.loads(_arg("--policies", '{"base": {}}'))
    kw = {"workers": int(_arg("--workers", "12")), "horizon": float(_arg("--horizon", "30")),
          "target": float(_arg("--target", "0.005")), "start": _arg("--start", "seed")}
    jobs = [(name, sc, pn, pol, int(s), kw) for s in _arg("--seeds", "0").split(",")
            for sc in _arg("--scenarios", "s2000_P50").split(",") for pn, pol in policies.items()]
    n = int(_arg("--jobs", "1"))
    for var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(var, "1")  # as in solve_parallel: numpy otherwise reserves memory for every core
    if n > 1:
        from concurrent.futures import ProcessPoolExecutor
        with ProcessPoolExecutor(n) as ex:
            for label in ex.map(_one, jobs):
                print(label, flush=True)
    else:
        for job in jobs:
            print(_one(job), flush=True)


def table(name: str, base: str = "base", within: tuple[str, ...] = ("0.02", "0.01", "0.005")) -> str:
    recs = [json.loads(f.read_text(encoding="utf-8")) for f in sorted((CPO / "results" / "lns_sim" / name).glob("*.json"))]
    by: dict[str, dict[str, list[dict]]] = {}
    for r in recs:
        by.setdefault(r["label"].split("__")[1], {}).setdefault(r["scenario"], []).append(r)
    pols = sorted(by, key=lambda p: (p != base, p))
    scs = sorted({r["scenario"] for r in recs})
    cap = max(r["horizon"] for r in recs)
    out = [f"Virtual seconds until the schedule is within a distance of the reference ({recs[0]['workers']} workers, "
           f"start: {recs[0]['start']}, median over seeds; > = some seed did not get there in {cap:.0f} s)"]
    for q in within:

        def med(p: str, sc: str) -> float | None:
            rs = by[p].get(sc)
            return None if not rs else statistics.median(cap if r["reach"][q] is None else r["reach"][q] for r in rs)

        out += ["", f"**Within {float(q):.1%}**", "", "| Scenario | " + " | ".join(pols) + " |",
                "|" + "---|" * (len(pols) + 1)]
        for sc in scs:
            cells = []
            for p in pols:
                m = med(p, sc)
                miss = any(r["reach"][q] is None for r in by[p].get(sc, []))
                cells.append("-" if m is None else (">" if miss else "") + f"{m:.1f}")
            out.append(f"| {sc} | " + " | ".join(cells) + " |")
        geo = []
        for p in pols:
            common = [sc for sc in scs if med(p, sc) is not None and med(base, sc) is not None]
            g = math.exp(sum(math.log(med(p, sc) + SHIFT) for sc in common) / len(common)) - SHIFT
            g0 = math.exp(sum(math.log(med(base, sc) + SHIFT) for sc in common) / len(common)) - SHIFT
            geo.append(f"{g:.1f} ({g / g0 - 1:+.0%})")
        out.append("| **shifted geo. mean** (against base) | " + " | ".join(geo) + " |")
    out += ["", "| Mean per run | " + " | ".join(pols) + " |", "|" + "---|" * (len(pols) + 1)]
    for key, title in (("tries", "sub-MIPs"), ("wins", "improving"), ("lost", "improving but thrown away")):
        row = [f"{statistics.mean(r['stats'][key] for rs in by[p].values() for r in rs):.0f}" for p in pols]
        out.append(f"| {title} | " + " | ".join(row) + " |")
    row = [f"{statistics.mean(r['final_gap_to_reference'] for rs in by[p].values() for r in rs):.2%}" for p in pols]
    out.append("| distance from the reference at the end | " + " | ".join(row) + " |")
    return "\n".join(out)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "run":
        run(sys.argv[2])
    elif cmd == "table":
        print(table(sys.argv[2], _arg("--base", "base")))
    else:
        print(__doc__)
