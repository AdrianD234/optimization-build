"""capopt's solve pipeline.

Penalised objective
    1. L0 = Lmin (cumulative funding first covers total spend).
    2. Solve MIP(L0) to proven optimality with parallel split-and-solve.
    3. While the workers run, the master LP-bounds every other L. A last year whose LP bound is not below the
       incumbent cannot contain a better schedule. Any L that survives gets its own split-and-solve run.
    OPT = min over L of MIP(L) (see formulation.py), so the result is proven when every L is solved or pruned.
No-penalty objective
    L = T-1 alone is exact: one split-and-solve run.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field

import highspy
import numpy as np

from . import instance as I
from .evaluate import evaluate
from .formulation import last_year_model
from .parallel import Node, _branch, _lp_node, solve_parallel
from .solve import new_highs


@dataclass
class Result:
    instance: str
    objective: float
    starts: dict[str, int] | None
    proven: bool
    dual_bound: float
    seconds: float
    trace: list[tuple[float, float]]
    last_years: dict[int, str] = field(default_factory=dict)  # L -> "solved" | "pruned (LP)" | "infeasible"
    log: list[str] = field(default_factory=list)


class _LPTree:
    """E16: a best-first LP tree for one last year L, grown one node at a time in the master's idle time, so a last
    year whose root LP bound beats the incumbent can still be pruned without its own MIP solve."""

    def __init__(self, inst: I.Instance, L: int, encoding: str, balance: str, max_expansions: int = 500):
        self.model = last_year_model(inst, L, encoding, balance)
        root = _lp_node(self.model, [])
        self.heap: list[Node] = [] if root is None else [root]
        self.expansions, self.max_expansions, self.stuck = 0, max_expansions, False

    @property
    def closed(self) -> bool:
        return not self.heap and not self.stuck

    def step(self, cutoff: float) -> None:
        import heapq
        while self.heap and self.heap[0].bound >= cutoff:
            heapq.heappop(self.heap)
        if not self.heap or self.stuck or self.expansions >= self.max_expansions:
            return
        node = heapq.heappop(self.heap)
        if not node.frac:  # an LP-integral node that beats the cutoff: only the MIP can settle this last year
            heapq.heappush(self.heap, node)
            self.stuck = True
            return
        self.expansions += 1
        for child in _branch(self.model, node):
            if child is not None and child.bound < cutoff:
                heapq.heappush(self.heap, child)


_YEARS: dict = {}  # worker side: the pulse model of every last year this worker has met


def _years_init(name: str, balance: str) -> None:
    _YEARS.clear()
    _YEARS.update(inst=I.load(name), balance=balance, models={})


def _year_grow(L: int, nodes: list | None, cutoff: float, k: int, seconds: float, cuts: int = 0,
               rows: list | None = None) -> tuple[float, float, list, int, list]:
    """One task of settle_last_years: grow the best-first LP tree of last year L below `nodes` (None = from its root) on
    this worker for `seconds`. The task that starts from the root first separates `cuts` rounds of shortfall cuts; every
    other one gets their `rows` for a model it has to build. Returns (lowest bound among the nodes pruned at the cutoff,
    bound of an LP-integral node below it or inf, the nodes still open, nodes expanded, the year's cut rows)."""
    import heapq
    end = time.time() + seconds
    model = _YEARS["models"].get(L)
    if model is None:
        model = _YEARS["models"][L] = last_year_model(_YEARS["inst"], L, "pulse", _YEARS["balance"])
        model.aux["keep_basis"] = True
        for row in rows or []:
            model.builder.row(*row)
        if nodes is None and cuts > 0:
            from .layers import mir_loop
            rows = mir_loop(model, cuts)[1]
    if nodes is None:
        root = _lp_node(model, [])
        nodes = [] if root is None else [root]
    heap, floor, stuck, grown = [n for n in nodes if n.bound < cutoff], np.inf, np.inf, 0
    floor = min([n.bound for n in nodes if n.bound >= cutoff], default=np.inf)
    heapq.heapify(heap)
    while heap and time.time() < end:
        if not heap[0].frac:  # LPs cannot settle this one: leave the year to a proof of its own
            stuck = heap[0].bound
            break
        grown += 1
        for child in _branch(model, heapq.heappop(heap), k, None, cutoff):
            if child is not None and child.bound < cutoff:
                heapq.heappush(heap, child)
            elif child is not None:
                floor = min(floor, child.bound)
    return floor, stuck, heap, grown, rows or []


def settle_last_years(name: str, lp: dict[int, float], cutoff: float, balance: str, k: int, seconds: float,
                      workers: int | None = None, log: list[str] | None = None, turn: float = 1.0,
                      cuts: int = 0, spread: int = 8) -> None:
    """R6 (E89): one best-first LP tree per last year whose bound in `lp` is below `cutoff`, on the pulse model with each
    LP starting from its parent's basis; the bounds they reach are written back to `lp`. Every year has a home worker
    that keeps its model and LP solver. The trees grow in turns of `turn` seconds, and after each turn a tree shares its
    open nodes with the workers that have run out of work, so a hard year gets the cores the easy ones no longer need.
    (One pool in which any worker takes any year's next LP spent its time building models: 20 workers x 19 years.)
    A year with an LP-integral node below the cutoff cannot be settled by LPs; it, and whatever is open after
    `seconds`, keeps its better bound and needs a proof of its own. The alternative is one solve_parallel call per year,
    each with a new pool and ramp-up.
    cuts: rounds of MIR cuts on the shortfall rows (E55) at the root of each tree, for instances with layers.
    spread: start at most this many workers per year (each has a model to build), and split a tree into as many parts."""
    import multiprocessing as mp
    from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
    t0 = time.time()
    todo = sorted((L for L in lp if lp[L] < cutoff), key=lambda L: lp[L])
    if not todo or seconds <= 0:
        return
    ctx, k = mp.get_context("spawn"), 4 if k < 0 else max(1, k)  # -1 = auto: these trees take the narrow choice
    n = min(workers or os.cpu_count() or 1, spread * len(todo))
    pools = [ProcessPoolExecutor(1, mp_context=ctx, initializer=_years_init, initargs=(name, balance)) for _ in range(n)]
    floor = {L: np.inf for L in todo}  # the lowest bound among each year's pruned nodes
    stuck: dict[int, float] = {}
    queue: list[tuple[int, list | None]] = [(L, None) for L in todo]  # parts of trees waiting for a worker
    free, knows = list(range(n)), [set() for _ in range(n)]  # knows: the years a worker holds a model of
    tasks: dict = {}
    grown, helped = 0, 0
    rows: dict[int, list] = {}  # each year's cut rows, for the workers that join its tree later
    try:
        for ex in pools:
            ex.submit(os.getpid)  # start them all now
        while (queue or tasks) and time.time() - t0 < seconds:
            while queue and free:
                L, nodes = queue.pop(0)
                if L in stuck:
                    stuck[L] = min([stuck[L]] + [x.bound for x in nodes or []])
                    continue
                w = min(free, key=lambda w: (L not in knows[w], len(knows[w])))
                free.remove(w)
                knows[w].add(L)
                left = seconds - (time.time() - t0)
                tasks[pools[w].submit(_year_grow, L, nodes, cutoff, k, max(0.0, min(turn, left)), cuts,
                                      rows.get(L))] = (w, L, nodes)
            done, _ = wait(list(tasks), timeout=0.5, return_when=FIRST_COMPLETED)
            for f in done:
                w, L, _ = tasks.pop(f)
                free.append(w)
                low, hit, nodes, m, rows[L] = f.result()
                grown += m
                floor[L] = min(floor[L], low)
                if hit < np.inf:
                    stuck[L] = min([stuck.get(L, np.inf)] + [x.bound for x in nodes])
                elif nodes:
                    nodes.sort()
                    parts = max(1, min(len(nodes), spread, len(free) - len(queue)))  # idle workers get a share each
                    helped += parts - 1
                    queue += [(L, nodes[i::parts]) for i in range(parts)]
        left_open = dict(stuck)
        for L, nodes in queue + [(L, nodes) for _, L, nodes in tasks.values()]:  # what the deadline cut off
            b = lp[L] if nodes is None else min(x.bound for x in nodes)
            left_open[L] = min(left_open.get(L, np.inf), b)
    finally:
        for ex in pools:
            ex.shutdown(wait=False, cancel_futures=True)
    for L in todo:
        lp[L] = max(lp[L], min(floor[L], left_open.get(L, np.inf)))
    if log is not None:
        log.append(f"last-year trees: {len(todo) - len(left_open)} of {len(todo)} settled in {time.time() - t0:.1f}s, "
                   f"{grown} nodes, {helped} parts handed to idle workers"
                   + (f"; still open: {', '.join(f'L={L}' for L in sorted(left_open))}" if left_open else ""))


def _warm_starts(inst: I.Instance, starts: dict) -> np.ndarray:
    """Start years from a plan's {id: year} map; projects the plan does not know start at their earliest option."""
    return np.array([int(starts.get(pid, a[0])) for pid, a in zip(inst.ids, inst.allowed)], dtype=np.int64)


def lp_bound(inst: I.Instance, L: int) -> float:
    """LP relaxation bound of MIP(L); +inf if no schedule can end by L."""
    try:
        m = last_year_model(inst, L, "pulse", "recursive")
    except ValueError:
        return np.inf
    h = new_highs(1)
    h.setOptionValue("output_flag", False)
    h.setOptionValue("solve_relaxation", True)
    m.builder.to_highs(h)
    h.run()
    if h.getModelStatus() != highspy.HighsModelStatus.kOptimal:
        return np.inf
    return m.user(h.getInfo().objective_function_value)


def screen_last_years(inst: I.Instance, Ls: list[int], cutoff: float = np.inf, threads: int | None = None,
                      log: list[str] | None = None) -> dict[int, float]:
    """E37: a lower bound on MIP(L) for every L in Ls. The O(T) cash floor (bounds.cash_floor_bound) settles each L it
    prunes at `cutoff`; the rest get their LP bound, solved in threads (HiGHS releases the GIL, so 12 LPs take about
    0.5 s instead of 3.4 s)."""
    from concurrent.futures import ThreadPoolExecutor

    from .bounds import cash_floor_bound
    t0 = time.time()
    out = {L: cash_floor_bound(inst, L) for L in Ls}
    need = [L for L in Ls if out[L] < cutoff]
    if need:
        new_highs(1)  # set the process-wide scheduler once, before threads create their own instances
        with ThreadPoolExecutor(min(len(need), threads or os.cpu_count() or 1)) as ex:
            for L, b in zip(need, ex.map(lambda L: lp_bound(inst, L), need)):
                out[L] = max(out[L], b)
    if log is not None:
        log.append(f"screen: {len(Ls)} last years, {len(Ls) - len(need)} settled by the cash floor, {len(need)} LPs, "
                   f"{time.time() - t0:.2f}s")
    return out


def repair_schedule(inst: I.Instance, starts: np.ndarray, time_limit: float = 10.0,
                    log: list[str] | None = None) -> np.ndarray | None:
    """E38: make a previous plan feasible for an edited instance, changing as little as possible. Starts that are no
    longer allowed move to the nearest allowed year. If the balance still goes negative (spend went up), a sub-MIP
    re-times only the projects that are active around the first negative year, plus the moved ones, with everything
    else fixed; the window widens until the sub-MIP finds a schedule. None if that fails within the time limit."""
    from .parallel import _fix_others, _highs
    t0 = time.time()
    st = np.array([int(a[np.argmin(np.abs(a - int(s)))]) for a, s in zip(inst.allowed, starts)], dtype=np.int64)
    moved = st != np.asarray(starts)
    if inst.precedence:  # projects in a broken sequencing rule are re-timed with the rest of the neighbourhood
        from .timing import violators
        for p in violators(inst.precedence, st):
            moved[p] = True
    if evaluate(inst, st)["feasible"]:
        if log is not None and moved.any():
            log.append(f"warm start repaired: {int(moved.sum())} starts moved to the nearest allowed year")
        return st
    spend = np.zeros(inst.T)
    for p, s0 in enumerate(st):
        sp = inst.spend[p][:max(0, inst.T - s0)]
        spend[s0:s0 + len(sp)] += sp
    net = np.cumsum(inst.F.astype(float) - spend)
    bad = np.nonzero(net < 0)[0]
    year = int(bad[0]) if len(bad) else int(st.max())
    ends = st + inst.last_nz
    Lp = max(inst.min_last_year(), int(ends.max()))
    # the plan's own last year first (a later one charges holding cost for extra years and skews the objective)
    for L, r in [(Lp, 2), (Lp, 4), (Lp, 8), (Lp, inst.T), (min(inst.T - 1, Lp + 2), inst.T)]:
        free = moved | ((st <= year + r) & (ends >= year - r))
        model = last_year_model(inst, L, "step", "cumulative")
        h = _highs(model, _fix_others(st, free), False, max(0.5, min(5.0, time_limit - (time.time() - t0))))
        if h is None:
            continue
        h.setOptionValue("mip_rel_gap", 1e-4)  # E38: polish, not just repair (1e-2 lost 0.5-1% of the plan's value)
        h.run()
        sol = h.getSolution()
        if sol.value_valid:
            cand = model.starts_from_solution(np.asarray(sol.col_value))
            if evaluate(inst, cand)["feasible"]:
                if log is not None:
                    log.append(f"warm start repaired: {int(free.sum())} projects re-timed around year {year} "
                               f"in {time.time() - t0:.1f}s")
                return cand
        if time.time() - t0 > time_limit:
            break
    return None


def _cut(best: float, rel_gap: float) -> float:
    """The pruning cutoff for an incumbent value: +inf without one (inf - rel_gap * inf would be NaN, and every
    comparison with NaN is False, which pruned every last year when MIP(Lmin) had no schedule at all)."""
    return best - rel_gap * abs(best) if best < np.inf else np.inf


PRESETS: dict[str, dict] = {}  # E37: filled below the pipeline; see docs/EXPERIMENTS.md E37


def solve(name: str, workers: int | None = None, time_limit: float = 900.0, n_leaves: int | None = 60,
          encoding: str = "step", balance: str = "cumulative", slice_seconds: float | None = None,
          lns_workers: int = 0, lns_seconds: float = 30.0, cut_rounds: int = 0, quick_seconds: float = 1.5,
          leaf_cutoff: bool = False, rel_gap: float = 1e-9, seed: int = 0, cutoff_after: float | None = None,
          sb_candidates: int = 0, lns_big: bool = True, warm_start: str | None = None,
          lns_after_rampup: bool = False, lns_patience: float | None = None, lns_alns: bool = True,
          lns_first: float = 0.0, steal_after: float | None = None, race_after: float | None = None,
          proof_options: dict | None = None, concurrent_proofs: bool = True,
          low_priority_proofs: bool = True, lp_screen: bool = False, preset: str | None = None,
          repair_warm: bool = True, rc_fix: bool = False, lns_rins: bool = False,
          primal_options: dict | None = None, lns_wait_incumbent: bool = False, lns_max_size: int = 45,
          root_extend: bool = False, best_first: bool = False, warm_triage: bool = False, cold_seed: bool = False,
          lns_merge: bool = False, lns_sub_gap: float = 0.0, lns_cross: int = 0,
          lazy_rampup: float = 0.0, tree_pulse: bool = False, tree_basis: bool = False,
          mega_first: int = 0, layer_cuts: int = 0, lp_dives: int = 0,
          lns_restart: float = 0.0, dive_tree: bool = False,
          lns_refill: bool = False, year_trees: float = 0.0,
          lns_stay: bool = False, lns_split: int = 0,
          core_workers: int = 0, core_seconds: float = 10.0) -> Result:
    """capopt's default pipeline (ladder rung I9: split-and-solve, 60 leaves, 1.5 s quick try, no static leaf cutoff).
    See docs/EXPERIMENTS.md for why each default was chosen.
    lns_big: the big-project LNS neighbourhood (E13), on by default (it only acts when lns_workers > 0).
    lns_alns: adaptive LNS neighbourhood selection (E20), on by default.
    warm_start: path to a solution JSON with "starts" (e.g. a previous plan); used as the first incumbent if feasible.
    The time counted includes loading it.
    concurrent_proofs (E34): with a warm incumbent, LP-bound every other last year first and start the proofs of the
    ones the LP cannot prune at once, in background threads with their own worker pools, alongside the main last year
    (whose tree leaves workers idle in its tail). Sound: a last year proven against the warm incumbent stays proven when
    the main solve improves the incumbent, and a better incumbent can only shrink the set of survivors.
    low_priority_proofs (E36): run those concurrent proofs below normal OS priority, so they use only idle cores.
    lp_screen (E37): with a warm incumbent, bound every last year up front (cash floor, then threaded LPs) and return
    at once when that already certifies the incumbent within rel_gap; last years the screen prunes are never solved.
    repair_warm (E38): a warm schedule that is infeasible for this instance (an edited model) is repaired with
    repair_schedule instead of being dropped; projects missing from it start at their earliest allowed year.
    rc_fix (E40): tighten start windows by reduced-cost fixing at the target cutoff before each tree (rc_fixings).
    lns_rins (E39): LNS also frees the projects where the incumbent and the root LP disagree.
    root_extend (E43): a leaf still in HiGHS's root node at the end of its slice gets a longer slice, not a re-split.
    best_first (E44): after the screen, solve the surviving last year with the lowest bound first, not the warm plan's
    own (a plan made for another objective, e.g. Total PV under dimension scoring, often ends in a worse last year).
    warm_triage (E44): when the screen finds the warm plan more than 3 x rel_gap from its bound, switch best_first on
    and the concurrent proofs off (proving every surviving last year against a weak plan swamps the machine).
    layer_cuts (E55): rounds of root MIR cuts on the layers' shortfall rows; 0 = off.
    mega_first (E49): branch on the k largest projects first (parallel.solve_parallel); 0 = off.
    lns_max_size (E39): cap on the projects one LNS neighbourhood frees (45 before E39).
    lns_wait_incumbent (E39): on a cold start the LNS workers join the tree until the first schedule appears.
    tree_pulse (E73): the tree's LPs (ramp-up, strong branching, re-splits, idle-time trees of other last years) are
    solved on the pulse twin of the step model: the same bounds for a fraction of the LP work (parallel.pulse_twin).
    lp_dives (P7, E79): on a cold start, build the first schedules from this many LP dives on the pulse twin; the tree
    starts only if none of them is within rel_gap of the root LP bound (see solve_parallel). 0 = off.
    year_trees (R6, E89): once the main last year is solved, give every other last year that its LP bound cannot prune
    an LP tree, all of them side by side with idle cores helping, for up to this many seconds; only the years still open after
    that get a proof of their own (see settle_last_years). 0 = off.
    lns_stay (P17, E92): with lns_restart, do not go back to a schedule that has not improved since LNS stalled on it.
    lns_split (P18, E95): this many LNS workers improve the leaves' best schedule from the start, apart from the others,
    until they take the lead (see solve_parallel). 0 = off.
    core_workers (P19, E97): this many LNS workers first search over the start years of the 16 largest projects for
    core_seconds, with the LP placing all the others anew for every move (see solve_parallel). 0 = off.
    lns_refill (P13, E86): with lns_restart, a stall with no other schedule at hand makes new leaves look for one.
    dive_tree (P12, E85): with lp_dives, the tree starts beside the dives, not after them (see solve_parallel).
    lns_restart (P11, E84): when LNS gains almost nothing for this many seconds, move it to another schedule that the
    tree's leaves found, and back if that one stalls too (see solve_parallel). 0 = off.
    tree_basis (E76): each tree LP of the parallel solve starts from its parent's basis (see solve_parallel).
    lazy_rampup (E72): with cold_seed, the tree is built only once the schedule is within this multiple of rel_gap
    of the root LP bound (see solve_parallel); 0 = at once.
    lns_cross (E71): LNS adds a crossover neighbourhood over the last `lns_cross` improving schedules (0 = off).
    lns_sub_gap (E70): LNS sub-MIPs stop at this share of the remaining gap instead of at optimality.
    lns_merge (E69): LNS merges a late win into the current incumbent instead of discarding it (see _lns_task).
    cold_seed (E68): on a cold start, build a schedule in milliseconds, start LNS on it at once and let the ramp-up
    prune against the live incumbent (see solve_parallel).
    primal_options (E39): HiGHS options for the leaves that search without the incumbent cutoff.
    preset (E37): a named option set from PRESETS ("1pct", "0.5pct") that stops at a certified gap. Arguments left at
    this function's defaults take the preset's values; any other value passed explicitly wins over the preset."""
    if preset is not None:
        if preset not in PRESETS:
            raise ValueError(f"unknown preset {preset!r}; choose from {sorted(PRESETS)}")
        import inspect
        given = {k: v for k, v in locals().items() if k in inspect.signature(solve).parameters}
        defaults = {k: p.default for k, p in inspect.signature(solve).parameters.items()}
        opts = {k: v for k, v in given.items() if k not in ("name", "preset") and v != defaults[k]}
        return solve(name, **{**PRESETS[preset], **opts})
    t0 = time.time()
    inst = I.load(name)
    log: list[str] = []
    status: dict[int, str] = {}
    if not inst.penalised and inst.cash_cap is None:  # idle cash free and uncapped: L = T-1 alone is exact
        L_order = [inst.T - 1]
        others: list[int] = []
    else:
        L0 = inst.min_last_year()
        L_order = [L0]
        others = list(range(L0 + 1, inst.T))
    lp: dict[int, float] = {}
    queue = list(others)
    trees: dict[int, _LPTree] = {}
    tree_pruned: set[int] = set()

    def idle(best: float) -> None:  # LP-bound one more last year while workers are busy
        for L, ev in cancels.items():  # E38: a concurrent proof the improved incumbent makes unnecessary
            if not ev.is_set() and lp.get(L, -np.inf) >= _cut(best, rel_gap):
                ev.set()
                log.append(f"L={L}: concurrent proof cancelled, LP-pruned by the improved incumbent at "
                           f"{time.time() - t0:.1f}s")
        if queue:
            L = queue.pop(0)
            from .bounds import cash_floor_bound
            floor = cash_floor_bound(inst, L)  # E37: no model build or LP when the cash floor already prunes L
            lp[L] = floor if floor >= _cut(best, rel_gap) else max(floor, lp_bound(inst, L))
            return
        if best == np.inf:
            return
        cut = _cut(best, rel_gap)
        for L in others:  # E16: grow an LP tree for a last year the root LP could not prune
            if L in tree_pruned or lp.get(L, np.inf) >= cut:
                continue
            if L not in trees:
                trees[L] = _LPTree(inst, L, "pulse" if tree_pulse else encoding, balance)  # E73: LPs only
            tree = trees[L]
            tree.step(cut)
            if tree.closed:
                tree_pruned.add(L)
                lp[L] = max(lp[L], cut)
                log.append(f"L={L}: pruned by an LP tree of {tree.expansions} expansions in idle time")
                continue
            if tree.stuck or tree.expansions >= tree.max_expansions:
                continue
            return

    best_obj, best_starts, dual, trace = np.inf, None, np.inf, []
    if warm_start is not None:
        import json
        from pathlib import Path
        st = _warm_starts(inst, json.loads(Path(warm_start).read_text(encoding="utf-8"))["starts"])
        ev = evaluate(inst, st)
        if not ev["feasible"] and repair_warm:  # E38: an edited instance: repair the previous plan, don't drop it
            fixed = repair_schedule(inst, st, log=log)
            if fixed is not None:
                st, ev = fixed, evaluate(inst, fixed)
        if ev["feasible"]:
            best_obj, best_starts = float(ev["objective"]), st
            trace.append((time.time() - t0, best_obj))
            log.append(f"warm start: objective {best_obj:.6f}")
            Lw = int(ev["last_build_year_index"])
            if others and Lw in others:  # solve the warm schedule's own last year first: LNS can work around it
                L_order = [Lw]
                others = [L for L in range(L0, inst.T) if L != Lw]
                queue = list(others)
                log.append(f"warm start ends in L={Lw}: solved first")
        else:
            log.append("warm start: infeasible for this instance, ignored")
    if lp_screen and best_starts is not None:  # E37: bound every last year now; maybe the warm schedule is enough
        cut = _cut(best_obj, rel_gap)
        lp.update(screen_last_years(inst, L_order + others, cut, workers, log))
        queue = []
        if min(lp.values()) >= cut:
            log.append("the screen certifies the warm schedule: no MIP solved")
            status = {L: "pruned (LP)" for L in lp}
            return Result(name, float(best_obj), inst.starts_to_dict(best_starts), True, float(min(lp.values())),
                          time.time() - t0, trace, status, log)
        for L in [L for L in L_order if lp[L] >= cut]:  # the warm schedule's own last year is settled already:
            L_order.remove(L)                              # it joins the pruned ones (status, bound) at the end
            others.append(L)
            log.append(f"L={L}: pruned by the screen")
        far = (best_obj - min(lp.values())) / abs(best_obj)
        if warm_triage and far > 3 * rel_gap:  # E44: a warm plan far from certified (made for another objective)
            best_first, concurrent_proofs = True, False
            log.append(f"warm triage: the warm plan is {far:.2%} from the screen bound: best-first, no concurrent proofs")
        if not L_order:  # solve the most promising surviving last year instead
            L_order = [min((L for L in others if lp[L] < cut), key=lambda L: lp[L])]
            others.remove(L_order[0])
        elif best_first:  # E44: a warm plan from another objective can end in the wrong last year
            Lb = min((L for L in L_order + others if lp[L] < cut), key=lambda L: lp[L])
            if Lb != L_order[0]:
                others.remove(Lb)
                others.append(L_order[0])
                log.append(f"best-first: L={Lb} (screen bound {lp[Lb]:.6g}) before the warm plan's L={L_order[0]} "
                           f"({lp[L_order[0]]:.6g})")
                L_order = [Lb]
    proven_all = True
    background: dict = {}  # E34: L -> future of its concurrent proof
    cancels: dict = {}  # E38: L -> event that stops its concurrent proof
    if concurrent_proofs and best_starts is not None and others:
        from concurrent.futures import ThreadPoolExecutor
        while queue:  # LP-bound every other last year now (seconds), so the survivors are known up front
            idle(best_obj)
        early = [L for L in others if lp[L] < _cut(best_obj, rel_gap)]
        if early:
            import threading
            tpe = ThreadPoolExecutor(len(early))
            for L in early:
                cancels[L] = threading.Event()
                background[L] = tpe.submit(
                    solve_parallel, name, L, workers, n_leaves, encoding, balance, time_limit,
                    incumbent=best_starts, t0=t0, slice_seconds=slice_seconds, leaf_cutoff=leaf_cutoff,
                    rel_gap=rel_gap, seed=seed, cutoff_after=0.0, sb_candidates=sb_candidates,
                    steal_after=steal_after, race_after=race_after, proof_options=proof_options,
                    low_priority=low_priority_proofs, cancel=cancels[L], rc_fix=rc_fix, mega_first=mega_first,
                    layer_cuts=layer_cuts, tree_pulse=tree_pulse, tree_basis=tree_basis)
            tpe.shutdown(wait=False)
            log.append(f"concurrent proofs started for L={early} at {time.time() - t0:.1f}s")
            others_idle = [L for L in others if L not in background]  # idle LP trees skip the ones being proven
            others[:] = others_idle + list(background)  # keep the full list for the final status table
            for L in background:
                tree_pruned.add(L)  # not pruned: exclude from idle trees; resolved from the background result below
    for L in L_order:
        r = solve_parallel(name, L, workers, n_leaves, encoding, balance, time_limit,  # relative to the shared t0
                           incumbent=best_starts, t0=t0, idle=idle, slice_seconds=slice_seconds,
                           lns_workers=lns_workers, lns_seconds=lns_seconds, cut_rounds=cut_rounds,
                           quick_seconds=quick_seconds, leaf_cutoff=leaf_cutoff, rel_gap=rel_gap, seed=seed,
                           cutoff_after=cutoff_after, sb_candidates=sb_candidates, lns_big=lns_big,
                           lns_after_rampup=lns_after_rampup, lns_patience=lns_patience, lns_alns=lns_alns,
                           lns_first=lns_first, steal_after=steal_after, race_after=race_after,
                           proof_options=proof_options, rc_fix=rc_fix, mega_first=mega_first, layer_cuts=layer_cuts, lns_rins=lns_rins,
                           primal_options=primal_options, lns_wait_incumbent=lns_wait_incumbent,
                           lns_max_size=lns_max_size, root_extend=root_extend, cold_seed=cold_seed,
                           lns_merge=lns_merge, lns_sub_gap=lns_sub_gap,
                           lns_cross=lns_cross, lazy_rampup=lazy_rampup, tree_pulse=tree_pulse, tree_basis=tree_basis,
                           lp_dives=lp_dives, lns_restart=lns_restart, dive_tree=dive_tree, lns_refill=lns_refill,
                           lns_stay=lns_stay, lns_split=lns_split,
                           core_workers=core_workers, core_seconds=core_seconds)
        log += [f"L={L}: " + s for s in r.log] + [f"L={L}: obj {r.objective:.6f} proven {r.proven} {r.seconds:.1f}s"]
        status[L] = "solved" if r.proven else "time limit"
        proven_all &= r.proven
        trace += r.trace
        if r.objective < best_obj:
            best_obj, best_starts = r.objective, r.starts
        dual = min(dual, r.dual_bound)
    # finish bounding the remaining last years, then solve any that could still hold a better schedule
    if lp_screen and queue:  # E37: the rest in threads, floor first (a cold start has no cutoff for the screen early)
        lp.update(screen_last_years(inst, queue, _cut(best_obj, rel_gap), workers, log))
        queue = []
    while queue:
        idle(best_obj)
    idle_cancel_check = [L for L, ev in cancels.items() if not ev.is_set()
                         and lp.get(L, -np.inf) >= _cut(best_obj, rel_gap)]
    for L in idle_cancel_check:  # E38: the final incumbent prunes it: stop it instead of waiting for it
        cancels[L].set()
        log.append(f"L={L}: concurrent proof cancelled, LP-pruned by the final incumbent")
    for L, fut in background.items():  # E34: collect the concurrent proofs
        r = fut.result()
        tree_pruned.discard(L)
        if cancels[L].is_set():  # E38: settled by its LP bound; whatever the cancelled proof reached is not needed
            status[L] = "pruned (LP)"
            dual = min(dual, lp[L])
            trace += r.trace
            if r.objective < best_obj:
                best_obj, best_starts = r.objective, r.starts
            continue
        log += [f"L={L}: " + s for s in r.log] + [f"L={L}: obj {r.objective:.6f} proven {r.proven} {r.seconds:.1f}s"]
        status[L] = "solved" if r.proven else "time limit"
        proven_all &= r.proven
        trace += r.trace
        if r.objective < best_obj:
            best_obj, best_starts = r.objective, r.starts
        dual = min(dual, r.dual_bound)
    if year_trees > 0 and best_obj < np.inf:
        open_years = {L: lp[L] for L in others if L not in background}
        settle_last_years(name, open_years, _cut(best_obj, rel_gap), balance, sb_candidates,
                          min(year_trees, time_limit - (time.time() - t0)), workers, log,
                          cuts=layer_cuts if inst.layers is not None else 0)
        lp.update(open_years)
    survivors = [L for L in others if L not in background and lp[L] < _cut(best_obj, rel_gap)]
    for L in others:
        if L not in background:
            status[L] = "pruned (LP)" if L not in survivors else status.get(L, "open")
    for L in sorted(survivors, key=lambda L: lp[L]):
        if lp[L] >= _cut(best_obj, rel_gap):  # an earlier survivor's schedule prunes it now
            status[L] = "pruned (LP)"
            dual = min(dual, lp[L])
            continue
        if time.time() - t0 >= time_limit:  # E37: out of time: report it open (its LP bound) instead of spawning a pool
            status[L] = "time limit"
            proven_all = False
            dual = min(dual, lp[L])
            continue
        # a surviving last year is a pure proof against a good incumbent: same tree settings, cutoff from the start
        # (time_limit is relative to the shared t0; subtracting the elapsed time here used to count it twice)
        r = solve_parallel(name, L, workers, n_leaves, encoding, balance, max(time.time() - t0 + 1.0, time_limit),
                           incumbent=best_starts, t0=t0, slice_seconds=slice_seconds, leaf_cutoff=leaf_cutoff,
                           rel_gap=rel_gap, seed=seed, cutoff_after=0.0, sb_candidates=sb_candidates,
                           steal_after=steal_after, race_after=race_after, proof_options=proof_options,
                           rc_fix=rc_fix, mega_first=mega_first, layer_cuts=layer_cuts, tree_pulse=tree_pulse, tree_basis=tree_basis)
        log.append(f"L={L}: obj {r.objective:.6f} proven {r.proven} {r.seconds:.1f}s")
        status[L] = "solved" if r.proven else "time limit"
        proven_all &= r.proven
        trace += r.trace
        if r.objective < best_obj:
            best_obj, best_starts = r.objective, r.starts
        dual = min(dual, r.dual_bound)
    if others:
        log.append(f"LP-pruned last years: {len(others) - len(survivors) - len(background)} of {len(others)}")
        dual = min([dual] + [lp[L] for L in others if L not in survivors and L not in background and lp[L] < dual])
    trace.sort()
    mono, run = [], np.inf
    for t, v in trace:
        if v < run:
            run = v
            mono.append((t, v))
    starts = None
    if best_starts is not None:
        ev = evaluate(inst, best_starts)
        assert ev["feasible"] and abs(ev["objective"] - best_obj) <= 1e-9 * abs(best_obj)
        starts = inst.starts_to_dict(best_starts)
    # plain Python types: a numpy bound (the cash floor) used to make `proven` a numpy bool, which json cannot write
    return Result(name, float(best_obj), starts, bool(proven_all and dual >= best_obj - rel_gap * abs(best_obj)),
                  float(dual), time.time() - t0, mono, status, log)


def solve_sequential(name: str, encoding: str = "step", balance: str = "cumulative", time_limit: float = 900.0,
                     threads: int = 1) -> Result:
    """The same decomposition with one plain HiGHS run per last year (no split-and-solve). Ladder rungs I1/I2."""
    from .solve import Trace
    from .solve import solve as highs_solve
    t0 = time.time()
    inst = I.load(name)
    tr = Trace(t0=time.perf_counter())
    L0 = inst.min_last_year() if (inst.penalised or inst.cash_cap is not None) else inst.T - 1
    m = last_year_model(inst, L0, encoding, balance)
    r = highs_solve(m, tr, threads=threads, time_limit=time_limit)
    best = tr.best
    proven = r.status == "Optimal"
    dual = r.dual_bound if r.dual_bound is not None else -np.inf
    status = {L0: "solved" if proven else "time limit"}
    log = [f"L={L0}: {r.status} {r.seconds:.1f}s nodes {r.nodes}"]
    if inst.penalised or inst.cash_cap is not None:  # LP-bound every other last year; solve the survivors
        for L in range(L0 + 1, inst.T):
            if lp_bound(inst, L) >= tr.best - 1e-9 * abs(tr.best):
                status[L] = "pruned (LP)"
                continue
            rL = highs_solve(last_year_model(inst, L, encoding, balance), tr, threads=threads,
                             time_limit=max(1.0, time_limit - (time.time() - t0)))
            status[L] = "solved" if rL.status == "Optimal" else "time limit"
            proven &= rL.status == "Optimal"
            if rL.dual_bound is not None:
                dual = min(dual, rL.dual_bound)
            log.append(f"L={L}: {rL.status} {rL.seconds:.1f}s nodes {rL.nodes}")
        best = tr.best
    trace = [(t, v) for t, v, _ in tr.points]
    starts = inst.starts_to_dict(tr.best_starts) if tr.best_starts is not None else None
    return Result(name, best, starts, bool(proven), dual, time.time() - t0, trace, status, log)


def solve_reference_highs(name: str, time_limit: float = 900.0, threads: int = 0) -> Result:
    """Baseline B0: stock HiGHS on the faithful port of the MindOpt reference model."""
    from .formulation import reference_bigm
    from .solve import Trace
    from .solve import solve as highs_solve
    t0 = time.time()
    inst = I.load(name)
    tr = Trace(t0=time.perf_counter())
    m = reference_bigm(inst)
    r = highs_solve(m, tr, threads=threads, time_limit=time_limit)
    trace = [(t, v) for t, v, _ in tr.points]
    starts = inst.starts_to_dict(tr.best_starts) if tr.best_starts is not None else None
    dual = r.dual_bound if r.dual_bound is not None else -np.inf
    return Result(name, tr.best, starts, r.status == "Optimal", dual, time.time() - t0, trace, {},
                  [f"{r.status} {r.seconds:.1f}s nodes {r.nodes}"])


# E37 presets: stop at a certified gap (incumbent vs proven bound over every last year) as fast as possible.
PRESETS.update({
    # E39/E42: 12 LNS workers (cold is LNS-limited: -11% pooled over 5 seeds), started after the ramp-up so warm
    # strong branching has all workers (-10% warm 0.5% on the envelope scenarios; cold has no incumbent to search yet)
    # E55: root MIR cuts on the layers' shortfall rows (act only on instances with distribution layers)
    # E66: warm triage on (acts only when the screen finds the warm plan > 3 x rel_gap from its bound: a plan from
    # another envelope or an edited model; then best-first and no concurrent proofs, which otherwise start ~45 pools)
    "1pct": dict(rel_gap=1e-2, lp_screen=True, quick_seconds=0.0, n_leaves=24, sb_candidates=4, lns_workers=12,
                 lns_seconds=1800.0, lns_after_rampup=True, cutoff_after=10.0, slice_seconds=10.0, layer_cuts=5,
                 warm_triage=True),
    "0.5pct": dict(rel_gap=5e-3, lp_screen=True, quick_seconds=0.0, n_leaves=24, sb_candidates=4, lns_workers=12,
                   lns_seconds=1800.0, lns_after_rampup=True, cutoff_after=10.0, slice_seconds=10.0, layer_cuts=5,
                   warm_triage=True),
})
