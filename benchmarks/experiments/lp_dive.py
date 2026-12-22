"""E79, tier 1: how good a schedule does an LP dive give, and for how much LP work? One core, idle priority.

    python benchmarks/experiments/lp_dive.py run <name> --scenarios s2000_P50,cfadsds_P95 [--k 4] [--lds 0]
    python benchmarks/experiments/lp_dive.py table <name>
    python benchmarks/experiments/lp_dive.py plan 8 --scenarios s2000_P50,cfadsds_P95

A cold solve has no schedule until the ramp-up ends and a leaf MIP returns its first one (E74: 6% to 440% off). The
root LP leaves only about a dozen of 233 projects fractional, so a dive on the pulse twin should reach a whole schedule
in a few dozen LPs. Rules, all started from the parent's basis (dual simplex):

    round    fix the fractional project with the largest spend at the option with the most LP weight
    lead     the same project, but solve the child LP of each of its k heaviest options and fix the best bound
    strong   the k fractional projects with the largest spend x fractionality, each at its two heaviest options:
             solve every child LP, fix the choice with the best bound (strong diving; off by default: it fixes small
             projects first, so the big ones are left to the end, at 100 times the iterations and a worse schedule)

A child LP that is infeasible is skipped; when every choice is infeasible the option is forbidden and the LP is solved
again. An LP-integral point is a schedule; it is scored with the exact evaluator. Counted: LPs, simplex iterations,
CPU seconds (time.process_time). `--lds n` adds n further dives per rule that avoid the first dive's first choices
(limited discrepancy). `plan n` replays the solver's own dives (capopt.dive, solve(lp_dives=n)) one after the other,
each giving up once its bound reaches the best schedule so far, and prints ratios only (`--dir layers --cuts 5`:
instances with fairness layers, with the presets' cuts on their shortfall rows).
Results go to private/cpo/results/<name>/ (gitignored); the table holds ratios only.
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


def _idle() -> None:
    if sys.platform == "win32":
        import ctypes
        k = ctypes.windll.kernel32
        k.GetCurrentProcess.restype = ctypes.c_void_p
        k.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k.SetPriorityClass(k.GetCurrentProcess(), 0x40)
    else:
        os.nice(19)


class Lp:
    """The pulse LP with bound changes kept in place, and its work counted."""

    def __init__(self, model):
        from capopt import parallel as P

        self.m = model
        self.h = P._highs(model, [], True, np.inf)
        self.ub = np.array(model.builder.ub, dtype=float)
        self.lps = self.iterations = 0
        self.cpu = 0.0

    def set_ub(self, cols, vals) -> None:
        cols = np.asarray(cols, dtype=np.int32)
        if len(cols):
            self.h.changeColsBounds(len(cols), cols, np.zeros(len(cols)), np.asarray(vals, dtype=float))

    def solve(self, basis=None):
        import highspy

        if basis is not None:
            self.h.setBasis(basis)
        c0 = time.process_time()
        self.h.run()
        self.cpu += time.process_time() - c0
        self.lps += 1
        self.iterations += int(self.h.getInfo().simplex_iteration_count)
        if self.h.getModelStatus() != highspy.HighsModelStatus.kOptimal:
            return None
        return (self.m.user(self.h.getInfo().objective_function_value), np.asarray(self.h.getSolution().col_value),
                self.h.getBasis())


def dive(lp: Lp, root, rule: str, k: int, avoid: set, log: list) -> tuple[np.ndarray | None, list]:
    """One dive from the root LP. Returns the starts (None if stuck) and the choices made."""
    m = lp.m
    spend = np.array([float(s.sum()) for s in m.inst.spend])
    cur, made, fixed = root, [], set()
    all_cols = np.concatenate([np.asarray(c) for c in m.start_cols])
    dead: set = set()
    lp.set_ub(all_cols, lp.ub[all_cols])
    try:
        for _ in range(4 * m.inst.n):
            _, x, basis = cur
            frac = []
            for p, cs in enumerate(m.start_cols):
                v = x[np.asarray(cs)]
                if v.max() < 1 - 1e-6:
                    order = np.argsort(-v)
                    frac.append((spend[p] * (1 - v.max()), p, [int(j) for j in order[:max(2, k)] if v[j] > 1e-6]))
            if not frac:
                return np.array([int(o[int(np.argmax(x[np.asarray(cs)]))]) for o, cs in zip(m.options, m.start_cols)]), made
            frac.sort(reverse=True)
            if rule in ("round", "lead"):
                _, p, js = max(frac, key=lambda f: spend[f[1]])
                choices = [(p, j) for j in js if (p, j) not in dead and (p, j) not in avoid]
                choices = choices or [(p, j) for j in js]
                choices = choices[:1] if rule == "round" else choices[:k]
            else:
                choices = [(p, j) for _, p, js in frac[:k] for j in js[:2]]
            allowed = [c for c in choices if c not in avoid and c not in dead] or [c for c in choices if c not in dead]
            best = None
            for p, j in allowed:
                cs = np.asarray(m.start_cols[p])
                off = np.delete(cs, j)
                lp.set_ub(off, np.zeros(len(off)))
                got = lp.solve(basis)
                keep = np.array([0.0 if (p, i) in dead else lp.ub[c] for i, c in enumerate(cs)])
                lp.set_ub(cs, keep)
                if got is None:
                    dead.add((p, j))
                    lp.set_ub(cs[[j]], [0.0])
                elif best is None or got[0] < best[0][0]:
                    best = (got, p, j)
            if best is None:  # every choice infeasible: those options are now forbidden, solve again
                cur = lp.solve(basis)
                if cur is None:
                    return None, made
                continue
            got, p, j = best
            cs = np.asarray(m.start_cols[p])
            off = np.delete(cs, j)
            lp.set_ub(off, np.zeros(len(off)))
            fixed.add(p)
            made.append((p, j))
            log.append(got[0])
            cur = got
        return None, made
    finally:
        lp.set_ub(all_cols, lp.ub[all_cols])


def reference(sc: str) -> float:
    """The reference objective the stored screens of this scenario were scored with (exact instance name only)."""
    got = []
    for f in (CPO / "results").glob(f"*/{sc}__*.json"):
        try:
            r = json.loads(f.read_text(encoding="utf8"))
        except ValueError:
            continue
        if not isinstance(r, dict) or not r.get("reference_objective"):
            continue
        if Path(str(r.get("instance", "")).replace("\\", "/")).stem == f"CPO233_{sc}":
            got.append(float(r["reference_objective"]))
    if got:
        return min(got)
    return float("nan")  # the table then shows only the distance from the root bound


def run(name: str) -> None:
    _idle()
    from capopt import instance as I
    from capopt.evaluate import evaluate
    from capopt.formulation import last_year_model

    k, lds = int(_arg("--k", "4")), int(_arg("--lds", "0"))
    out = CPO / "results" / name
    out.mkdir(parents=True, exist_ok=True)
    for sc in _arg("--scenarios", "s2000_P50").split(","):
        inst = I.load(CPO / "instances" / f"CPO233_{sc}.json")
        lp = Lp(last_year_model(inst, inst.min_last_year(), "pulse", "cumulative"))
        root = lp.solve()
        rec = {"scenario": sc, "root_bound": root[0], "root_cpu": lp.cpu, "root_iterations": lp.iterations, "dives": []}
        for rule in _arg("--rules", "round,lead").split(","):
            avoid: set = set()
            for d in range(1 + lds):
                lp.lps = lp.iterations = 0
                lp.cpu, log = 0.0, []
                starts, made = dive(lp, root, rule, k, avoid, log)
                ev = evaluate(inst, starts) if starts is not None else {"feasible": False}
                rec["dives"].append({"rule": rule, "dive": d, "lps": lp.lps, "iterations": lp.iterations, "cpu": lp.cpu,
                                     "fixed": len(made), "feasible": ev["feasible"], "objective": ev.get("objective"),
                                     "bounds": log, "starts": None if starts is None else starts.tolist()})
                avoid.add(made[d])  # the next dive takes another option at this depth
        rec["reference"] = reference(sc)
        (out / f"{sc}.json").write_text(json.dumps(rec), encoding="utf8")
        print(table(name, [sc]), flush=True)


def plan(n: int) -> None:
    """The dives solve(lp_dives=n) makes: quality of the first and of the best, and the work of the first, of the
    longest later one and of all together (the pool runs the later ones side by side)."""
    _idle()
    from capopt import instance as I
    from capopt.dive import dive_plan, lp_dive
    from capopt.evaluate import objective
    from capopt.formulation import last_year_model
    from capopt.parallel import _lp_node, _lp_solver

    print("| Scenario | First dive above root | Best above root | Best off reference | CPU s first | longest later | all | "
          "Gave up |\n|---|---|---|---|---|---|---|---|", flush=True)
    for sc in _arg("--scenarios", "s2000_P50").split(","):
        inst = I.load(CPO / "instances" / _arg("--dir", ".") / f"CPO233_{sc}.json")
        model = last_year_model(inst, inst.min_last_year(), "pulse", "cumulative")
        if int(_arg("--cuts", "0")):  # R5: with the layers' cuts on the shortfall rows, as the solver now dives
            from capopt.layers import mir_loop
            mir_loop(model, int(_arg("--cuts", "0")))
        root = _lp_node(model, []).bound
        best, objs, cpu = np.inf, [], []
        for width, deviate in dive_plan(n):
            c0 = time.process_time()
            st, _ = lp_dive(model, _lp_solver(model), width, deviate, lambda b: b >= best)
            cpu.append(time.process_time() - c0)
            objs.append(objective(inst, st) if st is not None else np.inf)
            best = min(best, objs[-1])
        above = lambda v: f"{(v - root) / abs(v):.2%}" if v < np.inf else "none"  # noqa: E731
        ref = reference(sc)
        print(f"| {sc} | {above(objs[0])} | {above(best)} | {(best - ref) / abs(ref):.2%} | {cpu[0]:.2f} | "
              f"{max(cpu[1:], default=0):.2f} | {sum(cpu):.2f} | {sum(o == np.inf for o in objs)} of {n} |", flush=True)


def table(name: str, only: list[str] | None = None) -> str:
    rows = ["| Scenario | Root bound below reference | Rule | Dive | Projects fixed | LPs | Iterations | CPU s | "
            "Schedule off by | Above the root bound |",
            "|---|---|---|---|---|---|---|---|---|---|"]
    for f in sorted((CPO / "results" / name).glob("*.json")):
        r = json.loads(f.read_text(encoding="utf8"))
        if only and r["scenario"] not in only:
            continue
        ref = r["reference"]
        for d in r["dives"]:
            off = f"{(d['objective'] - ref) / abs(ref):.3%}" if d["feasible"] else "none"
            top = f"{(d['objective'] - r['root_bound']) / abs(d['objective']):.3%}" if d["feasible"] else "none"
            rows.append(f"| {r['scenario']} | {(ref - r['root_bound']) / abs(ref):.3%} | {d['rule']} | {d['dive']} | "
                        f"{d['fixed']} | {d['lps']} | {d['iterations']} | {d['cpu']:.2f} | {off} | {top} |")
    return "\n".join(rows)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if sys.argv[1] == "run":
        run(sys.argv[2])
    elif sys.argv[1] == "plan":
        plan(int(sys.argv[2]))
    else:
        print(table(sys.argv[2]))
