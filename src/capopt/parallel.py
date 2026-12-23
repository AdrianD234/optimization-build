"""Parallel split-and-solve: capopt's own parallel branch-and-bound layer on top of (single-threaded) HiGHS.

HiGHS' MIP search is sequential, so on a 20-thread machine most of the hardware idles. We split the model into
disjoint subproblems ("leaves") with a best-first ramp-up tree whose nodes are LP relaxations, then solve leaves in
worker processes. Workers share one incumbent (value + schedule) through shared memory:

* each leaf starts with HiGHS' `objective_bound` = the shared incumbent (nodes that cannot beat it are pruned), and
* the interrupt callback stops a leaf as soon as its dual bound reaches the shared incumbent.

A branching decision is `(p, s, side)`: project p starts <= s (side 0) or > s (side 1). Decisions are translated to
column bounds for either encoding, so leaves can use any formulation.
"""
from __future__ import annotations

import heapq
import json
import multiprocessing as mp
import os
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path

import highspy
import numpy as np

from . import instance as I
from .dive import dive_plan, lp_dive
from .evaluate import evaluate, objective
from .formulation import Model, last_year_model
from .solve import new_highs, sink, sink_bound

Split = tuple[int, int, int]  # (project, start year, side): side 0 => start <= s, side 1 => start > s


def split_bounds(model: Model, splits: list[Split]) -> tuple[list[int], list[float], list[float]] | None:
    """Column bound changes for a list of decisions; None if the decisions leave a project with no option."""
    lo_opt = [0] * model.inst.n
    hi_opt = [len(o) - 1 for o in model.options]
    for p, s, side in splits:
        j = int(np.searchsorted(model.options[p], s, side="right")) - 1  # last option <= s
        if side == 0:
            hi_opt[p] = min(hi_opt[p], j)
        else:
            lo_opt[p] = max(lo_opt[p], j + 1)
    cols, lbs, ubs = [], [], []
    for p in {sp[0] for sp in splits}:
        lo, hi = lo_opt[p], hi_opt[p]
        if lo > hi:
            return None
        cs = model.start_cols[p]
        if model.encoding == "pulse":
            for j, c in enumerate(cs):
                if j < lo or j > hi:
                    cols.append(c); lbs.append(0.0); ubs.append(0.0)
        else:  # step: z_j = started by option j; z_j = 0 for j < lo, z_j = 1 for j >= hi (last option implicit)
            for j, c in enumerate(cs):
                if j < lo:
                    cols.append(c); lbs.append(0.0); ubs.append(0.0)
                elif j >= hi:
                    cols.append(c); lbs.append(1.0); ubs.append(1.0)
    return cols, lbs, ubs


def _highs(model: Model, splits: list[Split], relax: bool, time_limit: float, seed: int = 0,
           rel_gap: float = 1e-9) -> highspy.Highs | None:
    h = new_highs(1)
    h.setOptionValue("output_flag", False)
    h.setOptionValue("time_limit", float(time_limit))
    h.setOptionValue("mip_rel_gap", float(rel_gap))
    h.setOptionValue("mip_abs_gap", 1e-6)
    h.setOptionValue("random_seed", int(seed))
    model.builder.to_highs(h)
    if relax:
        h.setOptionValue("solve_relaxation", True)
    bc = split_bounds(model, splits)
    if bc is None:
        return None
    cols, lbs, ubs = bc
    if cols:
        h.changeColsBounds(len(cols), np.array(cols, dtype=np.int32), np.array(lbs), np.array(ubs))
    return h


@dataclass(order=True)
class Node:
    bound: float
    splits: list[Split] = field(compare=False)
    frac: list[tuple[float, int, int]] = field(compare=False, default_factory=list)  # (score, p, s) candidates
    n_frac: int = field(compare=False, default=0)  # projects fractional in the LP (all of them, not just the top 32)
    basis: tuple | None = field(compare=False, default=None, repr=False)  # R2: its LP's optimal basis (_pack_basis)


def _lp_solver(model: Model) -> highspy.Highs:
    """One LP-relaxation HiGHS instance per model, reused across tree nodes: a node only changes column bounds, so
    dual simplex warm-starts from the previous basis instead of rebuilding the model and solving it cold. On the
    233-project CPO models this took the 60-leaf ramp-up from ~40 s to a few seconds. Rebuilt when the model gains
    rows (root cuts). No time limit: HiGHS counts `time_limit` over the object's whole life, so a 60 s cap made every
    node LP after the first minute of tree work return "time limit", which used to read as infeasible (pruned).
    The solver lives on the model itself: a module-level cache keyed by id(model) handed a garbage-collected model's
    solver to a new model that reused its id and had the same row count but other columns (an IndexError in
    _lp_node, seen in CI after a warm-start repair built and dropped sub-models)."""
    cached = model.aux.get("lp_solver")
    if cached is None or cached[1] != len(model.builder.row_lo):
        cached = (_highs(model, [], True, np.inf), len(model.builder.row_lo))
        model.aux["lp_solver"] = cached
    return cached[0]


def pulse_twin(model: Model, balance: str) -> Model:
    """E73: `model` again in the pulse encoding, for the tree's LPs only. Both encodings describe the same schedules
    and have the same LP relaxation (step z_j is the running sum of pulse x_j), and a decision (project, year, side)
    means the same in either, so nodes and leaves pass between them unchanged. The pulse form has one row per project
    and per year instead of one per start option: on the 233-project CPO models about 300 rows against 5,600-8,900,
    and the ramp-up's LPs cost 3.7-7.7 times less CPU for the same root bound (one thread, 12 scenarios; the tree can
    differ where candidates tie). The MIPs in the leaves and in LNS keep the step encoding, which HiGHS branches on
    better (exp01)."""
    twin = last_year_model(model.inst, model.L, "pulse", balance)
    twin.aux["twin"] = True  # workers solve its LPs on a pulse twin of their own (_sb_task)
    if model.aux.get("priority"):
        twin.aux["priority"] = model.aux["priority"]
    return twin


_STATUS = {int(s): s for s in highspy.HighsBasisStatus.__members__.values()}
_LOWER, _BASIC, _UPPER, _ZERO = (int(getattr(highspy.HighsBasisStatus, k)) for k in ("kLower", "kBasic", "kUpper", "kZero"))


def _basis_frame(model: Model) -> tuple:
    """Per model: where a nonbasic column or row sits when its value does not say (no finite bound on one side), the
    upper bounds, and which columns and rows have two distinct finite bounds, so the value has to decide."""
    b = model.builder
    frame = model.aux.get("basis_frame")
    if frame is None or len(frame[1][0]) != len(b.row_lo):
        out = []
        for lo, hi in ((b.lb, b.ub), (b.row_lo, b.row_hi)):
            lo, hi = np.asarray(lo, dtype=float), np.asarray(hi, dtype=float)
            fl, fh = lo > -1e29, hi < 1e29
            out.append((np.where(fl, _LOWER, np.where(fh, _UPPER, _ZERO)).astype(np.int8), hi, fl & fh & (hi > lo)))
        frame = model.aux["basis_frame"] = tuple(out)
    return frame


def _pack_basis(model: Model, h: highspy.Highs, x: np.ndarray) -> tuple | None:
    """R2: the optimal basis of the LP `h` has just solved, small enough to travel with a task: the basic variables
    and the nonbasic columns and rows that sit at their upper bound. On the 233-project pulse models this is 2 kB and
    0.04 ms to pack, 0.3-0.4 ms to unpack, against 25-45 ms for the LP; reading the full status vectors through
    highspy costs 1.6-2.5 ms (one Python object per entry)."""
    (_, col_hi, col_two), (_, row_hi, row_two) = _basis_frame(model)
    status, basic = h.getBasicVariables()
    if status != highspy.HighsStatus.kOk or len(basic) != len(row_hi):
        return None
    basic = np.asarray(basic, dtype=np.int32)
    rows = np.asarray(h.getSolution().row_value)

    def up(v: np.ndarray, hi: np.ndarray, two: np.ndarray) -> np.ndarray:
        i = np.nonzero(two)[0]  # both bounds finite
        return i[v[i] >= hi[i] - 1e-9 * np.maximum(1.0, np.abs(hi[i]))].astype(np.int32)

    return len(col_hi), basic, up(x, col_hi, col_two), up(rows, row_hi, row_two)


def _unpack_basis(model: Model, packed: tuple | None) -> highspy.HighsBasis | None:
    """The basis for HiGHS, or None if it was made for another shape of model (rows added since). A nonbasic entry on
    the wrong bound costs simplex iterations, never correctness: the LP is solved to optimality from any basis."""
    (col, _, _), (row, _, _) = _basis_frame(model)
    if packed is None or packed[0] != len(col) or len(packed[1]) != len(row):
        return None
    _, basic, up_cols, up_rows = packed
    col, row = col.copy(), row.copy()
    col[up_cols] = _UPPER
    row[up_rows] = _UPPER
    col[basic[basic >= 0]] = _BASIC
    row[-basic[basic < 0] - 1] = _BASIC
    out = highspy.HighsBasis()
    out.col_status = [_STATUS[i] for i in col.tolist()]
    out.row_status = [_STATUS[i] for i in row.tolist()]
    out.valid = True
    return out


def _lp_node(model: Model, splits: list[Split], basis: tuple | None = None) -> Node | None:
    """The LP relaxation under `splits`, or None if it is infeasible. basis (R2): the packed basis to start from, in
    practice the parent's; without one the solver starts from the last LP it solved. A model with aux["keep_basis"]
    returns nodes that carry their own basis."""
    bc = split_bounds(model, splits)
    if bc is None:
        return None
    h = _lp_solver(model)
    cols, lbs, ubs = bc
    idx = np.array(cols, dtype=np.int32)
    if cols:
        h.changeColsBounds(len(cols), idx, np.array(lbs), np.array(ubs))
    start = _unpack_basis(model, basis) if basis is not None else None
    if start is not None:
        h.setBasis(start)  # a refusal leaves the solver on its own basis
    packed = None
    try:
        h.run()
        status = h.getModelStatus()
        if status not in (highspy.HighsModelStatus.kOptimal, highspy.HighsModelStatus.kInfeasible):
            # never prune on anything but proven infeasibility: retry once from a cold, fresh solver
            cold = _highs(model, splits, True, np.inf)
            cold.run()
            status = cold.getModelStatus()
            if status not in (highspy.HighsModelStatus.kOptimal, highspy.HighsModelStatus.kInfeasible):
                # E44: a numerically hard node LP (seen with a PV floor at exactly PV*): keep the node open with no
                # bound and nothing to branch on, so it becomes a MIP leaf; never prune it, never fail the solve
                return Node(-np.inf, splits, [], 0)
            h_used = cold
        else:
            h_used = h
        ok = status == highspy.HighsModelStatus.kOptimal
        x = np.asarray(h_used.getSolution().col_value) if ok else None
        obj = h_used.getInfo().objective_function_value if ok else None
        if ok and model.aux.get("keep_basis"):
            packed = _pack_basis(model, h_used, x)
    finally:  # restore the model's own bounds for the next node
        if cols:
            h.changeColsBounds(len(cols), idx, np.array([model.builder.lb[c] for c in cols]),
                               np.array([model.builder.ub[c] for c in cols]))
    if not ok:
        return None  # proven infeasible
    cand = []
    inst = model.inst
    for p, (opts, cols) in enumerate(zip(model.options, model.start_cols)):
        vals = x[cols]
        # cumulative "started by option j" probabilities
        cum = np.cumsum(vals) if model.encoding == "pulse" else vals
        weight = float(inst.spend[p].sum())
        for j in range(len(cols) - (1 if model.encoding == "pulse" else 0)):
            f = min(cum[j], 1.0 - cum[j])
            if f > 1e-6:
                cand.append((f * weight, p, int(opts[j])))
    cand.sort(reverse=True)
    n_frac = len({p for _, p, _ in cand})
    pri = model.aux.get("priority")
    if pri:  # E49: branch on the priority projects (the mega-projects) while any of them is fractional
        first = [c for c in cand if c[1] in pri]
        if first:
            cand = first
    return Node(model.user(obj), splits, cand[:32], n_frac, packed)


def _branch(model: Model, node: Node, sb_candidates: int = 0, pool=None,
            cutoff: float = np.inf) -> tuple[Node | None, Node | None]:
    """The two children of `node`. Default: split on the top-scored fractional candidate (fractionality x spend).
    E11 (sb_candidates=k): strong branching. Solve both child LPs of the top k candidates and keep the split with
    the best product of bound gains (an infeasible child scores infinite: that split is a fixing). The gap anatomy study
    measured 219 LP nodes to a 1e-4 gap this way, against 849 with the default rule.
    E12 (pool given): the candidates' child LPs run on the worker pool, one task per candidate."""
    kids = lambda p, s: (_lp_node(model, node.splits + [(p, s, 0)], node.basis),  # noqa: E731
                         _lp_node(model, node.splits + [(p, s, 1)], node.basis))
    if sb_candidates <= 1:
        _, p, s = node.frac[0]
        return kids(p, s)
    cands = [(p, s) for _, p, s in node.frac[:sb_candidates]]
    if pool is None:
        results = [kids(p, s) for p, s in cands]
    else:
        twin, keep = bool(model.aux.get("twin")), bool(model.aux.get("keep_basis"))
        results = [f.result() for f in [pool.submit(_sb_task, node.splits, p, s, twin, node.basis, keep)
                                        for p, s in cands]]
    return _sb_pick(node, results, cutoff)


def _sb_pick(node: Node, results, cutoff: float = np.inf) -> tuple[Node | None, Node | None]:
    """The candidate (pair of child nodes) with the best product of bound gains, first one wins ties.
    E22: each gain is capped at the node's distance to the cutoff. A child past the cutoff is pruned however far
    past it lands; uncapped, such overshoots inflated the product and picked weak splits on the CFADS scenarios
    (docs/research/CFADS_BOUND_STALL.md)."""
    eps = 1e-6 + 1e-12 * abs(node.bound)
    cap = max(eps, cutoff - node.bound) if np.isfinite(cutoff) else np.inf
    best, best_score = None, -1.0
    for kids in results:
        gains = [cap if c is None else min(cap, max(eps, c.bound - node.bound)) for c in kids]
        score = gains[0] * gains[1]
        if score > best_score:
            best, best_score = kids, score
        if score == np.inf:
            break
    return best


def rc_fixings(model: Model, cutoff: float) -> list[Split]:
    """E40: start-window tightening by reduced-cost fixing against a cutoff (in objective units). At the root LP
    optimum z with reduced costs d, every feasible point has value >= z + d_j (x_j - x_j*) (Lagrangian bound). So a step
    column at 0 with z + d_j above the cutoff can be fixed to 0 ("starts later than option j"), and one at 1 with
    z - d_j above it can be fixed to 1 ("starts by option j"): every schedule excluded has value >= cutoff. With the
    cutoff at the target gap (incumbent - rel_gap |incumbent|) the threshold is far looser than at 1e-5. Returns the
    fixings as splits ([] for the pulse encoding, or if nothing qualifies)."""
    if model.encoding != "step" or not np.isfinite(cutoff):
        return []
    h = _highs(model, [], True, np.inf)
    h.run()
    if h.getModelStatus() != highspy.HighsModelStatus.kOptimal:
        return []
    sol = h.getSolution()
    x, d = np.asarray(sol.col_value), np.asarray(sol.col_dual)
    slack = model.solver_units(cutoff) - h.getInfo().objective_function_value
    if slack <= 0:
        return []  # the root LP already reaches the cutoff: nothing to tighten (the caller prunes)
    margin = slack + 1e-9 * abs(model.solver_units(cutoff)) + 1e-9
    out: list[Split] = []
    for p, (opts, cols) in enumerate(zip(model.options, model.start_cols)):
        for j, c in enumerate(cols):
            if x[c] < 1e-9 and d[c] > margin:
                out.append((p, int(opts[j]), 1))
            elif x[c] > 1 - 1e-9 and -d[c] > margin:
                out.append((p, int(opts[j]), 0))
    return out


def ramp_up(model: Model, n_leaves: int, cutoff: float | Callable[[], float] = np.inf, sb_candidates: int = 0,
            pool=None, width: int = 1, pruned_bounds: list[float] | None = None,
            deadline: float = np.inf, root_splits: list[Split] | None = None,
            root: Node | None = None) -> tuple[list[Node], int]:
    """Best-first LP tree until `n_leaves` open leaves remain. Returns (leaves sorted by bound, nodes pruned).
    With strong branching on a pool, the `width` best open nodes are expanded together so the pool stays busy.
    pruned_bounds (E37): if given, the LP bounds of the pruned nodes are appended to it, so the caller can report the
    real global bound (a node pruned at a coarse target gap can sit up to that gap below the incumbent).
    deadline (E37): stop expanding at this wall-clock time; the open nodes become the leaves.
    root_splits (E40): decisions every node starts from (e.g. reduced-cost fixings).
    cutoff (E68): a number, or a function returning the current one. A function lets the tree prune against a
    schedule that other workers keep improving while the ramp-up runs; it must never increase.
    root (E70): the root node if the caller has already solved it (it must include root_splits)."""
    cut = cutoff if callable(cutoff) else (lambda: cutoff)
    if pool is not None and sb_candidates >= 1 and width > 1:  # E37: k = 1 (plain branching) batches on the pool too
        return _ramp_up_batched(model, n_leaves, cut, sb_candidates, pool, width, pruned_bounds, deadline,
                                root_splits, root)
    pb = pruned_bounds if pruned_bounds is not None else []
    root = root if root is not None else _lp_node(model, list(root_splits or []))
    if root is None:
        return [], 0
    heap = [root]
    done: list[Node] = []
    pruned = 0
    while heap and len(heap) + len(done) < n_leaves and time.time() < deadline:
        node = heapq.heappop(heap)
        if node.bound >= cut():
            pruned += 1
            pb.append(node.bound)
            continue
        if not node.frac:  # LP integral: nothing to split on; keep as a leaf
            done.append(node)
            continue
        for child in _branch(model, node, sb_candidates, pool, cut()):
            if child is None or child.bound >= cut():
                pruned += 1
                if child is not None:
                    pb.append(child.bound)
                continue
            heapq.heappush(heap, child)
    leaves = sorted(heap + done)
    return leaves, pruned


def _ramp_up_batched(model: Model, n_leaves: int, cut: Callable[[], float], k: int, pool, width: int,
                     pruned_bounds: list[float] | None = None, deadline: float = np.inf,
                     root_splits: list[Split] | None = None, root: Node | None = None) -> tuple[list[Node], int]:
    pb = pruned_bounds if pruned_bounds is not None else []
    root = root if root is not None else _lp_node(model, list(root_splits or []))
    if root is None:
        return [], 0
    heap = [root]
    done: list[Node] = []
    pruned = 0
    while heap and len(heap) + len(done) < n_leaves and time.time() < deadline:
        batch: list[Node] = []
        while heap and len(batch) < width and len(heap) + len(done) + 2 * len(batch) < n_leaves:
            node = heapq.heappop(heap)
            if node.bound >= cut():
                pruned += 1
                pb.append(node.bound)
            elif not node.frac:
                done.append(node)
            else:
                batch.append(node)
        twin, keep = bool(model.aux.get("twin")), bool(model.aux.get("keep_basis"))
        futs = [[pool.submit(_sb_task, n.splits, p, s, twin, n.basis, keep) for _, p, s in n.frac[:k]] for n in batch]
        for node, fl in zip(batch, futs):
            for child in _sb_pick(node, [f.result() for f in fl], cut()):
                if child is None or child.bound >= cut():
                    pruned += 1
                    if child is not None:
                        pb.append(child.bound)
                    continue
                heapq.heappush(heap, child)
    return sorted(heap + done), pruned


# ---- worker side --------------------------------------------------------------------------------------------------
_W: dict = {}


def _lower_priority() -> None:
    """E36: run this worker below normal OS priority, so it only uses cores the main solve leaves idle."""
    if sys.platform == "win32":
        import ctypes
        k = ctypes.windll.kernel32
        k.GetCurrentProcess.restype = ctypes.c_void_p  # a pointer-sized pseudo-handle: untyped, it gets truncated
        k.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        if not k.SetPriorityClass(k.GetCurrentProcess(), 0x4000):  # BELOW_NORMAL_PRIORITY_CLASS
            raise OSError("SetPriorityClass failed")
    else:
        os.nice(10)


def _init(best_val, best_starts, lock, stop, name, L, encoding, balance, cuts_path=None, rel_gap=1e-9, live=None,
          steal=None, proof_options=None, low_priority=False, primal_options=None, priority=None, gbound=None,
          ring=None, second=None, dive_next=None, core=None):
    if low_priority:
        _lower_priority()
    model = last_year_model(I.load(name), L, encoding, balance)
    if priority:
        model.aux["priority"] = set(priority)
    _W.update(best_val=best_val, best_starts=best_starts, lock=lock, stop=stop, model=model, cuts_path=cuts_path,
              cuts_loaded=False, twin_rows=[], rel_gap=rel_gap, live=live, steal=steal, proof_options=proof_options or {},
              primal_options=primal_options or {}, gbound=gbound, ring=ring, second=second,
              dive_next=dive_next, balance=balance, core=core)


def _load_cuts() -> None:
    """Append the master's root cuts (written to cuts_path before any task that needs them is submitted; a dive or an
    LNS task may come before them and does without)."""
    if _W["cuts_loaded"] or not _W["cuts_path"] or not Path(_W["cuts_path"]).exists():
        return
    cuts = json.loads(Path(_W["cuts_path"]).read_text(encoding="utf-8"))
    for row in cuts["model"]:
        _W["model"].builder.row(*row)
    _W["twin_rows"] = cuts["twin"]
    _W["cuts_loaded"] = True


def _twin() -> Model:
    """This worker's pulse twin of the model (built on first use), with the master's cuts on it once they exist (R5)."""
    _load_cuts()
    if _W.get("twin") is None:
        _W["twin"] = pulse_twin(_W["model"], _W["balance"])
    while _W.get("twin_rows"):
        _W["twin"].builder.row(*_W["twin_rows"].pop(0))
    return _W["twin"]


def _sb_task(splits: list[Split], p: int, s: int, twin: bool = False, basis: tuple | None = None,
             keep: bool = False) -> tuple[Node | None, Node | None]:
    """E12: one strong-branching candidate's two child LPs, on a worker (same model and cuts as the master).
    twin (E73): solve them on the worker's pulse twin of the model.
    basis, keep (R2): start both children from the parent's basis instead of the last LP this worker happened to
    solve, and send each child's basis back with it."""
    _load_cuts()
    model: Model = _W["model"]
    if twin:
        model = _twin()
    if keep:
        model.aux["keep_basis"] = True
    return _lp_node(model, splits + [(p, s, 0)], basis), _lp_node(model, splits + [(p, s, 1)], basis)


def _offer(starts: np.ndarray, obj: float) -> None:
    with _W["lock"]:
        if _W["stop"].value:  # the master has finished: copies still winding down must not change the result
            return
        if obj < _W["best_val"].value:
            _W["best_val"].value = obj
            _W["best_starts"][:] = [int(s) for s in starts]


def _offer_second(starts: np.ndarray, obj: float, force: bool = False) -> None:
    """P11: keep the best schedule of the second search (see solve_parallel's lns_restart).
    force (P19): take it whatever its value, for a schedule from a better pattern of large projects."""
    with _W["lock"]:
        if obj < _W["second"][0].value or (force and _W["second"][2].value == 0):
            _W["second"][0].value = obj
            _W["second"][1][:] = [int(s) for s in starts]


def _turn(second: tuple, ring: tuple | None, turn: int) -> bool:
    """P11: hand LNS over to the other search, unless that has happened since `turn` was read. Call with the lock
    held. The crossover ring starts empty: its schedules belong to the search that is being left."""
    if second[2].value != turn:
        return False
    if turn % 2:  # back to the best schedule; the slot waits for a new one
        second[0].value = np.inf
    second[2].value = turn + 1
    if ring is not None:
        ring[1].value = 0
    return True


def _dive_task(width: int, deviate: int | None, t0: float, deadline: float) -> dict:
    """P7: one LP dive (capopt.dive) on this worker's pulse twin; the schedule goes to the shared incumbent. Given up
    once its LP bound reaches the incumbent."""
    model: Model = _W["model"]
    if model.encoding != "pulse":
        model = _twin()
    start = time.time()
    st, lps = lp_dive(model, _lp_solver(model), width, deviate,
                      lambda b: bool(_W["stop"].value) or time.time() > deadline or b >= _W["best_val"].value)
    v = objective(model.inst, st) if st is not None else np.inf
    found = []
    if v < _W["best_val"].value:
        _offer(st, v)
        found.append((time.time() - t0, v))
    return {"found": found, "objective": v, "lps": lps, "seconds": time.time() - start}


def _core_task(k: int, seed: int, t0: float, seconds: float, deadline: float, first: bool = True) -> dict:
    """P19: core search (capopt.core) on this worker for `seconds`, from the pattern of the k largest projects in the
    shared incumbent. The workers share the best pattern: each goes on from it after a local optimum, with random moves
    of its own. A local optimum that beats it, or comes within 0.05%, becomes a schedule by a dive. All but the `first`
    worker leave the incumbent's own pattern with such moves right away: checking that it is a local optimum takes
    one worker a few seconds."""
    from .core import Pattern, core_search, largest
    start, shared = time.time(), _W["core"]
    twin = _W["model"] if _W["model"].encoding == "pulse" else _twin()
    while _W["best_val"].value == np.inf:
        if time.time() - start > seconds or _W["stop"].value:
            return {"found": [], "lps": 0, "optima": 0, "seconds": 0.0, "best": np.inf}
        time.sleep(0.05)
    big = largest(twin, k)
    with _W["lock"]:
        st = [int(s) for s in _W["best_starts"][:]]
    lp, found = Pattern(twin, _highs(twin, [], True, np.inf), big), []

    def optimum(v: float, pattern: dict) -> dict:
        with _W["lock"]:
            top = float(shared[0].value)
            near = v < top + 5e-4 * abs(v) and abs(v - top) > 1e-9 * abs(v)
            if v < top:
                shared[0].value = v
                shared[1][:len(big)] = [pattern[p] for p in big]
        if near and v < _W["best_val"].value:
            obj, s = np.inf, None
            for width in (1, 4):
                got, _ = lp_dive(twin, _lp_solver(twin), width, None,
                                 lambda b: bool(_W["stop"].value) or time.time() > deadline, fixed=pattern)
                val = objective(twin.inst, got) if got is not None else np.inf
                if val < obj:
                    obj, s = val, got
            if obj < _W["best_val"].value:
                _offer(s, obj)
                found.append((time.time() - t0, obj))
            elif obj < np.inf and _W.get("second") is not None:
                _offer_second(s, obj, force=v < top)
        with _W["lock"]:
            return dict(zip(big, [int(s) for s in shared[1][:len(big)]]))

    best, _, optima = core_search(lp, {p: st[p] for p in big}, np.random.default_rng(seed),
                                  min(seconds, deadline - time.time()), kick_first=not first, stop=lambda: bool(_W["stop"].value),
                                  optimum=optimum)
    return {"found": found, "lps": lp.lps, "optima": optima, "seconds": time.time() - start, "best": float(best)}


def _core_lns_task(core_args: tuple, seconds: float, lns_args: tuple) -> dict:
    """P19: core search first, then LNS on the same worker."""
    c = _core_task(*core_args)
    r = _lns_task(max(0.0, seconds - c["seconds"]), *lns_args)
    return dict(r, found=c.pop("found") + r["found"], core=c)


def _join(second: tuple, ring: tuple | None) -> None:
    """P18: the second search has taken the lead: from now on every LNS worker improves the best schedule. Call with
    the lock held. The crossover ring starts empty: its schedules belong to the search that fell behind."""
    if second[2].value == 0:
        second[2].value = 2
        if ring is not None:
            ring[1].value = 0


def _solve_leaf(splits: list[Split], time_limit: float, seed: int, t0: float, leaf_cutoff: bool = True,
                slot: int = -1, start_bound: float = -np.inf) -> dict:
    _load_cuts()
    model: Model = _W["model"]
    h = _highs(model, splits, False, time_limit, seed, _W["rel_gap"])
    if h is None:
        return {"status": "empty", "bound": np.inf, "found": []}
    if leaf_cutoff:  # start the leaf with the shared incumbent as HiGHS' objective bound (exp05: can hurt)
        h.setOptionValue("objective_bound", model.solver_units(float(_W["best_val"].value)))
        for key, val in _W.get("proof_options", {}).items():  # E30: proof-phase settings (e.g. no heuristics)
            if h.setOptionValue(key, val) != highspy.HighsStatus.kOk:  # highspy only returns an error status
                raise ValueError(f"HiGHS rejected proof option {key}={val!r}")
    else:
        for key, val in _W.get("primal_options", {}).items():  # E39: settings for leaves that search without a cutoff
            if h.setOptionValue(key, val) != highspy.HighsStatus.kOk:
                raise ValueError(f"HiGHS rejected primal option {key}={val!r}")
    found = []

    def on_improve(e):
        st = model.starts_from_solution(np.asarray(e.data_out.mip_solution))
        obj = objective(model.inst, st)
        found.append((time.time() - t0, obj))
        if _W.get("second") is not None and obj >= _W["best_val"].value:
            _offer_second(st, obj)  # P11: too poor to be the incumbent, but another place to search from
        _offer(st, obj)

    live = _W.get("live")
    if live is not None and slot >= 0:
        live[slot] = start_bound
    steal = _W.get("steal") if slot >= 0 else None  # E27: the master sets steal[slot] to take this leaf back

    def on_interrupt(e):
        db = model.user(e.data_out.mip_dual_bound)
        if live is not None and slot >= 0 and db > live[slot]:
            live[slot] = db  # E1: the master reads this live bound for the global gap and the leaf census
        if db >= _W["best_val"].value - _W["rel_gap"] * abs(_W["best_val"].value):
            e.data_in.user_interrupt = True
        elif steal is not None and steal[slot]:
            e.data_in.user_interrupt = True
        elif _W["stop"].value:  # E38: the master has finished or was cancelled: this leaf's result is not needed
            e.data_in.user_interrupt = True

    h.cbMipImprovingSolution.subscribe(on_improve)
    h.cbMipInterrupt.subscribe(on_interrupt)
    h.run()
    info = h.getInfo()
    status = h.modelStatusToString(h.getModelStatus())
    best = _W["best_val"].value
    bound = model.user(info.mip_dual_bound)
    if status in ("Infeasible",) or (status != "Optimal" and bound >= best - _W["rel_gap"] * abs(best)):
        # E37: a pruned subtree keeps its real dual bound (it used to be raised to the incumbent, which overstated the
        # final bound by up to rel_gap: harmless at 1e-5, misleading at the presets' 1e-2)
        bound = np.inf if status == "Infeasible" else bound
        status = "pruned"
    elif status == "Optimal":
        obj = model.user(info.objective_function_value)
        if not np.isfinite(bound):  # HiGHS reports the dual bound with the optimum; fall back to it only if missing
            bound = obj
    elif steal is not None and steal[slot]:
        status = "stolen"  # an open subtree handed back to the master: it must be re-split, never closed
    bound = max(bound, start_bound)  # a subtree's bound never falls below the bound it started with
    return {"status": status, "bound": float(bound), "found": found, "nodes": int(info.mip_node_count)}


def _fix_others(starts: np.ndarray, free: np.ndarray) -> list[Split]:
    """Decisions that pin every non-free project to its start in `starts`."""
    out: list[Split] = []
    for p in np.nonzero(~free)[0]:
        s = int(starts[p])
        out += [(int(p), s, 0), (int(p), s - 1, 1)]
    return out


def _lp_starts(model: Model) -> tuple[np.ndarray, np.ndarray]:
    """E39: per project, the root LP's mean start year and whether the LP splits it over several starts (cached per
    worker)."""
    cached = _W.get("lp_starts")
    if cached is not None:
        return cached
    h = _lp_solver(model)
    h.run()
    x = np.asarray(h.getSolution().col_value)
    mean, frac = np.zeros(model.inst.n), np.zeros(model.inst.n, dtype=bool)
    for p, (opts, cols) in enumerate(zip(model.options, model.start_cols)):
        v = x[cols]
        cum = np.cumsum(v) if model.encoding == "pulse" else np.append(v, 1.0)
        pr = np.clip(np.diff(np.concatenate([[0.0], np.minimum(cum, 1.0)])), 0.0, 1.0)
        mean[p] = float((pr * opts[:len(pr)]).sum() / max(pr.sum(), 1e-12))
        frac[p] = (pr > 1e-6).sum() > 1
    _W["lp_starts"] = (mean, frac)
    return mean, frac


def _lns_task(seconds: float, seed: int, t0: float, sub_limit: float = 3.0, big: bool = False,
              patience: float | None = None, alns: bool = False, rins: bool = False, max_size: int = 45,
              merge: bool = False, sub_gap: float = 0.0, cross: bool = False, apart: bool = False) -> dict:
    """Large-neighbourhood search around the shared incumbent: free a time window or a random set of projects, fix the
    rest, solve the sub-MIP exactly with the incumbent as cutoff. Neighbourhood sizes adapt to sub-MIP outcomes.
    big (E13): add a big-project neighbourhood. Free 1-3 of the largest projects (top 10% by spend) plus a random
    set of others, with a 3x longer sub-MIP limit. The gap anatomy study found the optimum moves a few big, long
    projects by 1-19 years, which the window and hot-spot neighbourhoods rarely allow.
    patience (E18): return to the tree once the shared incumbent has not improved for this many seconds.
    rins (E39): add an LP-disagreement neighbourhood. Free the projects whose incumbent start is at least a year from
    the root LP's mean start, or that the LP splits, sampled down to the current size and topped up at random. A poor
    early incumbent (a cold start) is wrong mostly where it disagrees with the LP.
    merge (E69): a sub-MIP that improves the schedule it started from often finishes after another worker has already
    moved the shared incumbent, and its schedule is then usually worse than the new one and is thrown away (78% of
    the improving sub-MIPs in the stored cold preset runs). With merge, such a late win is first replayed on top of
    the current incumbent: the projects this sub-MIP moved take their new starts, everything else keeps the
    incumbent's. The merged schedule is scored exactly and offered if it beats both. The counts are returned either way.
    cross (E71): add a crossover neighbourhood. Every improving sub-MIP result, kept or not, goes into a small ring
    shared by the workers. The crossover frees the projects on which the incumbent and the ring's schedules disagree
    and lets each move only inside the span of starts those schedules give it; everything else stays put. On one
    thread, one such solve over 12 improvements of the same schedule gained 1.8-2.3 times the best of them, and 4-5
    times the gain per second of an ordinary neighbourhood; replaying the improvements on top of each other gained
    only 1.2 times (their cash use clashes).
    apart (P18): this worker belongs to the second search (see solve_parallel's lns_split): it improves the leaves'
    schedule, with a crossover ring of its own, until that search takes the lead.
    sub_gap (E70): stop each sub-MIP once its own gap is below this share of what the incumbent still has to gain for
    the certificate (its gap to the master's live bound, less the target gap; 5% is assumed until a bound exists).
    0 solves every sub-MIP to optimality, as before. On one thread a sub-MIP makes most of its gain in the first
    10-20% of its time: stopping at a 1e-3 gap from a schedule 1% off gave 2.4-3.3 times the improvement per second.
    Close to the certificate the rule turns exact again, where small gains are all that is left.
    alns (E20): pick neighbourhood kinds by adaptive weights (a win scores 10, an exhausted neighbourhood 1, a timeout
    0; weights move 20% toward the latest score, floor 0.2) instead of uniformly. Per-kind stats are returned either way."""
    _load_cuts()
    model: Model = _W["model"]
    inst = model.inst
    rng = np.random.default_rng(seed)
    deadline = time.time() + seconds
    size = min(25, max_size)
    found, tries, wins = [], 0, 0
    late = merged = lost = 0  # E69: wins that finish after the shared incumbent moved; merged in; thrown away
    big_ids = np.argsort([-float(sp.sum()) for sp in inst.spend])[:max(5, inst.n // 10)]
    opt_sets = [set(int(x) for x in o) for o in model.options]
    base_kinds = 4 if inst.penalised else 3
    n_kinds = base_kinds + (1 if big else 0) + (1 if rins else 0)
    rins_kind = n_kinds - 1 if rins else -1
    second = _W.get("second")  # P11: (value, starts, turn); on odd turns LNS works on this schedule
    main_ring = ring = _W.get("ring") if cross else None  # E71: (schedules, pushes so far), shared by the workers
    cross_kind = n_kinds if ring is not None else -1
    n_kinds += ring is not None
    weights = np.ones(n_kinds)
    k_tries, k_wins, k_secs = np.zeros(n_kinds, int), np.zeros(n_kinds, int), np.zeros(n_kinds)
    k_gain = np.zeros(n_kinds)  # basis points of the objective gained against the schedule each sub-MIP started from
    last_val, last_t = _W["best_val"].value, time.time()
    while time.time() < deadline and not _W["stop"].value:
        if _W["best_val"].value < last_val:
            last_val, last_t = _W["best_val"].value, time.time()
        elif patience is not None and time.time() - last_t > patience:
            break
        if _W["best_val"].value == np.inf:
            time.sleep(0.2)
            continue
        with _W["lock"]:
            turn = int(second[2].value) if second is not None else 0
            other = turn % 2 == 1 or (apart and turn == 0 and second[0].value < np.inf)
            at = (second[1], second[0]) if other else (_W["best_starts"], _W["best_val"])
            cur, cur_val = np.array(at[0][:], dtype=np.int64), at[1].value
        if main_ring is not None:
            ring = second[3] if other and apart else main_ring
        kind = int(rng.choice(n_kinds, p=weights / weights.sum())) if alns else int(rng.integers(n_kinds))
        limit = sub_limit
        span = None
        if kind == cross_kind:  # E71: the span of the incumbent and the recent improving schedules
            with _W["lock"]:
                m = min(int(ring[1].value), len(ring[0]) // inst.n)
                recent = np.array(ring[0][:m * inst.n], dtype=np.int64).reshape(m, inst.n)
                newest = (int(ring[1].value) - 1) % max(1, len(ring[0]) // inst.n)
            span = crossover_span(cur, recent[[(newest - i) % m for i in range(m)]] if m else recent)
            if span is None:  # nothing to combine yet: a random subset instead (scored under its own kind)
                kind = 1
        if span is not None:
            free = span[1] > span[0]
        elif kind == rins_kind:  # E39: projects where the incumbent and the root LP disagree
            mean, frac = _lp_starts(model)
            cand = np.nonzero((np.abs(cur - mean) >= 1.0) | frac)[0]
            free = np.zeros(inst.n, dtype=bool)
            if len(cand):
                free[rng.choice(cand, size=min(size, len(cand)), replace=False)] = True
            if free.sum() < size // 2:
                free[rng.choice(inst.n, size=size // 2, replace=False)] = True
        elif kind == base_kinds and big:  # E13: big projects plus a random set of others
            free = np.zeros(inst.n, dtype=bool)
            free[rng.choice(inst.n, size=min(size, inst.n), replace=False)] = True
            free[rng.choice(big_ids, size=int(rng.integers(1, 4)), replace=False)] = True
            limit = 3 * sub_limit
        elif kind == 3:  # cash hot spot: projects active around a year whose cash sits in the expensive tiers
            ev = evaluate(inst, cur)
            if ev["feasible"]:
                closing = np.asarray(ev["closing_balance_units"][:ev["last_build_year_index"]], dtype=float)
                excess = np.maximum(0.0, closing - inst.base_frac * np.maximum(0.0, inst.F[:len(closing)]))
                w = excess + 1e-9 * closing.max(initial=1.0) + 1e-12
                a = int(rng.choice(len(w), p=w / w.sum())) if len(w) else 0
            else:
                a = int(rng.integers(0, int(cur.max()) + 1))
            ends = cur + inst.last_nz
            r = int(rng.integers(1, 4))
            free = (cur <= a + r) & (ends >= a - r)
        elif kind == 0:  # time window of starts
            a = int(rng.integers(0, max(1, int(cur.max()) - 2)))
            free = (cur >= a) & (cur <= a + int(rng.integers(2, 6)))
        elif kind == 1:  # random subset
            free = np.zeros(inst.n, dtype=bool)
            free[rng.choice(inst.n, size=min(size, inst.n), replace=False)] = True
        else:  # projects active in a year window (they share that window's cash)
            a = int(rng.integers(0, int(cur.max()) + 1))
            ends = cur + inst.last_nz
            free = (cur <= a + 2) & (ends >= a)
        if kind not in (base_kinds, rins_kind, cross_kind) and (free.sum() < 5 or free.sum() > size + 15):  # windows
            idx = np.nonzero(free)[0] if free.sum() > size + 15 else np.arange(inst.n)
            free = np.zeros(inst.n, dtype=bool)
            free[rng.choice(idx, size=min(size, len(idx)), replace=False)] = True
        # projects whose incumbent start is not an option of this last year's model must be free, or fixing fails
        free = free | np.array([int(cur[q]) not in opt_sets[q] for q in range(inst.n)])
        stop_gap = 1e-9
        if sub_gap > 0:  # E70: a share of what is left to close
            gb = _W["gbound"].value if _W.get("gbound") is not None else -np.inf
            left = (cur_val - gb) / abs(cur_val) if np.isfinite(gb) and cur_val != 0 else 0.05
            stop_gap = max(1e-9, sub_gap * (left - _W["rel_gap"]))
        splits = _fix_others(cur, free)
        if span is not None:  # the freed projects stay inside the span (a misfit project has no window: fully free)
            for q in np.nonzero(span[1] > span[0])[0]:
                splits += [(int(q), int(span[1][q]), 0), (int(q), int(span[0][q]) - 1, 1)]
        h = _highs(model, splits, False, min(limit, max(0.1, deadline - time.time())), int(seed + tries), stop_gap)
        tries += 1
        if h is None:
            continue
        h.setOptionValue("objective_bound", model.solver_units(float(cur_val)))
        h.setSolution(_vec_solution(model, cur))

        def on_interrupt(e):  # E37: stop the sub-MIP as soon as the master is done (it used to finish first, up to 9 s)
            if _W["stop"].value:
                e.data_in.user_interrupt = True
        h.cbMipInterrupt.subscribe(on_interrupt)
        ts = time.time()
        h.run()
        status = h.modelStatusToString(h.getModelStatus())
        sol = h.getSolution()
        won = False
        if sol.value_valid:
            st = model.starts_from_solution(np.asarray(sol.col_value))
            obj = objective(inst, st)
            if obj < cur_val - 1e-9 * abs(cur_val):
                k_gain[kind] += (cur_val - obj) / abs(cur_val) * 1e4
                same = second is None or second[2].value == turn  # P11: False once LNS was handed over meanwhile
                if ring is not None and same:  # E71: remember it for the crossover, whether or not it becomes the incumbent
                    with _W["lock"]:
                        slot = int(ring[1].value) % (len(ring[0]) // inst.n)
                        ring[0][slot * inst.n:(slot + 1) * inst.n] = [int(x) for x in st]
                        ring[1].value += 1
                with _W["lock"]:
                    at = (second[1], second[0]) if other and same else (_W["best_starts"], _W["best_val"])
                    now_val = at[1].value
                    now = np.array(at[0][:], dtype=np.int64) if now_val < cur_val else None
                if now is not None:  # E69: the shared incumbent moved while this sub-MIP ran
                    late += 1
                    if merge:
                        both = replay_moves(cur, st, now)
                        both_val = objective(inst, both)  # exact; inf when the two sets of moves do not fit together
                        if both_val < min(obj, now_val):
                            st, obj = both, both_val
                            merged += 1
                    lost += obj >= now_val
                if other and same:  # P11: the second search; once it is ahead there is only one again
                    if obj < _W["best_val"].value:
                        _offer(st, obj)
                        with _W["lock"]:
                            if apart:
                                _join(second, main_ring)
                            else:
                                _turn(second, ring, turn)
                    else:
                        _offer_second(st, obj)
                else:
                    _offer(st, obj)
                found.append((time.time() - t0, obj))
                wins += 1
                won = True
        k_tries[kind] += 1
        k_wins[kind] += won
        k_secs[kind] += time.time() - ts
        score = 10.0 if won else (1.0 if status == "Optimal" else 0.0)
        weights[kind] = max(0.2, 0.8 * weights[kind] + 0.2 * score)
        if kind != cross_kind:  # the crossover's size is set by the ring, not by `size`
            size = min(max_size, size + 2) if status == "Optimal" else max(12, size - 3)
    return {"tries": tries, "wins": wins, "found": found, "late": (int(late), int(merged), int(lost)),
            "kinds": [(int(a), int(b), float(c), float(d)) for a, b, c, d in zip(k_tries, k_wins, k_secs, k_gain)]}


def _dive_lns_task(plan: list[tuple[int, int | None]], t0: float, deadline: float, seconds: float,
                   lns_args: tuple) -> dict:
    """P12: dives while there are any left (the workers share one counter), then LNS on the same worker."""
    found, dived = [], []
    while not _W["stop"].value and time.time() < deadline:
        with _W["lock"]:
            i = int(_W["dive_next"].value)
            _W["dive_next"].value = i + 1
        if i >= len(plan):
            break
        d = _dive_task(*plan[i], t0, deadline)
        found += d.pop("found")
        dived.append(d)
    r = _lns_task(max(0.0, min(seconds, deadline - time.time())), *lns_args)
    return dict(r, found=found + r["found"], dives=dived)


def crossover_span(cur: np.ndarray, recent: np.ndarray, max_free: int = 120) -> tuple[np.ndarray, np.ndarray] | None:
    """E71: per project, the earliest and latest start over the incumbent `cur` and the schedules in `recent` (newest
    first). Schedules are added while at most `max_free` projects end up with more than one start; None if no
    schedule differs from the incumbent."""
    lo, hi = cur.copy(), cur.copy()
    used = 0
    for st in recent:
        lo2, hi2 = np.minimum(lo, st), np.maximum(hi, st)
        if int((hi2 > lo2).sum()) > max_free:
            break
        used += bool((st != cur).any())
        lo, hi = lo2, hi2
    return (lo, hi) if used else None


def replay_moves(base: np.ndarray, improved: np.ndarray, current: np.ndarray) -> np.ndarray:
    """E69: `current` with the moves that turned `base` into `improved` applied on top (projects the improvement left
    alone keep their start in `current`). The caller scores the result: the two sets of moves may not fit together."""
    out = np.array(current, dtype=np.int64)
    moved = np.asarray(improved) != np.asarray(base)
    out[moved] = np.asarray(improved)[moved]
    return out


def _vec_solution(model: Model, starts: np.ndarray) -> highspy.HighsSolution:
    sol = highspy.HighsSolution()
    vec = model.solution_vector(starts)
    if vec is not None:
        sol.col_value = vec.tolist()
        sol.value_valid = True
    return sol


# ---- master -------------------------------------------------------------------------------------------------------
@dataclass
class ParallelResult:
    objective: float
    starts: np.ndarray | None
    dual_bound: float
    proven: bool
    seconds: float
    trace: list[tuple[float, float]]
    leaves: int
    pruned_at_rampup: int
    log: list[str]


def mega_projects(inst, k: int) -> list[int]:
    """E49: the k projects with the largest total spend (the lumps behind the layers' Jensen gap)."""
    if k <= 0:
        return []
    return sorted(range(inst.n), key=lambda p: -int(inst.spend[p].sum()))[:k]


def solve_parallel(name: str, L: int, workers: int | None = None, n_leaves: int | None = None, encoding: str = "step",
                   balance: str = "cumulative", time_limit: float = 900.0, incumbent: np.ndarray | None = None,
                   t0: float | None = None, idle: Callable[[float], None] | None = None,
                   slice_seconds: float | None = None, slice_growth: float = 1.5, lns_workers: int = 0,
                   lns_seconds: float = 30.0, cut_rounds: int = 0, quick_seconds: float = 0.0,
                   leaf_cutoff: bool = True, rel_gap: float = 1e-9, seed: int = 0,
                   cutoff_after: float | None = None, sb_candidates: int = 0, lns_big: bool = False,
                   lns_after_rampup: bool = False, lns_patience: float | None = None,
                   lns_alns: bool = False, lns_first: float = 0.0,
                   steal_after: float | None = None, race_after: float | None = None,
                   max_racers: int = 4, proof_options: dict | None = None,
                   low_priority: bool = False, cancel=None, rc_fix: bool = False, lns_rins: bool = False,
                   primal_options: dict | None = None, lns_wait_incumbent: bool = False,
                   lns_max_size: int = 45, root_extend: bool = False, mega_first: int = 0,
                   layer_cuts: int = 0, cold_seed: bool = False, lns_merge: bool = False,
                   lns_sub_gap: float = 0.0, lns_cross: int = 0, lazy_rampup: float = 0.0,
                   tree_pulse: bool = False, tree_basis: bool = False,
                   lp_dives: int = 0, lns_restart: float = 0.0,
                   dive_tree: bool = False, lns_refill: bool = False,
                   lns_stay: bool = False, lns_split: int = 0,
                   core_workers: int = 0, core_seconds: float = 10.0, core_size: int = 16) -> ParallelResult:
    """Solve the fixed-last-year model for one L to proven optimality with split-and-solve.

    Leaves wait in a best-first queue. With `slice_seconds`, a leaf that is still open after its time slice comes back
    to the master, which re-splits it on its LP solution; the children go back into the queue with a slice
    `slice_growth` times longer. Hard subtrees get spread over idle workers, and every restart picks up the latest
    shared incumbent as its cutoff.

    lns_workers: that many workers run LNS around the shared incumbent for `lns_seconds` before joining the tree.
    cut_rounds: rounds of the root cover-cut loop (cuts.py), run once by the master and shipped to every worker.
    quick_seconds: while the worker pool spawns, the master tries to solve the whole model directly for this long, so
        an easy instance is finished before the parallel machinery is even up.
    The pool starts spawning first; the quick try, the cut loop and the ramp-up all overlap process start-up.
    cutoff_after (E2): leaves launched this many seconds after the start get the shared incumbent as HiGHS'
        objective_bound even when leaf_cutoff is False (search without a cutoff early, prove with one late).
    E1: each running leaf has a slot in a shared array where its worker writes its live dual bound, so the global bound
        (and the streamed gap) is exact rather than frozen at launch values; re-split children inherit the parent's
        bound; the log ends with a census of the leaves whose bounds were worst.
    lns_big (E13): LNS also uses the big-project neighbourhood (see _lns_task).
    lns_after_rampup (E15): submit the LNS workers only after the ramp-up, so strong branching has the whole pool (useful
        with a good warm start, when early LNS matters less).
    lns_patience (E18): an LNS worker joins the tree once the incumbent has not improved for this many seconds.
    steal_after (E27): work stealing. When the queue is empty and at most half the tree workers are busy, the running
        leaf with the weakest live bound that has run at least this many seconds is interrupted and re-split, so idle
        workers get its subtrees instead of waiting for a slice to expire. None = off. The log reports tree
        utilization either way.
    race_after (E28): racing. When nothing is queued, an incumbent exists and a tree worker is idle, start one more
        copy (another seed, same splits and deadline) of the open leaf group with the weakest bound whose oldest
        running copy has run at least this many seconds, up to `max_racers` copies per group. The first copy to finish the subtree
        (optimal, pruned, infeasible) closes it and the others are stopped; a group ending open is re-split or closed
        only when its last copy ends, with the best bound any copy reached. None = off.
    cancel (E38): a threading.Event; once set, the master stops at its next loop and returns what it has (a concurrent
        proof that an improved incumbent made unnecessary).
    rc_fix (E40): with an incumbent, tighten every project's start window by reduced-cost fixing at the target cutoff
        before the ramp-up (rc_fixings); the tree (not LNS) works inside the tightened windows.
    low_priority (E36): the worker processes run below normal OS priority (used for concurrent proofs of other last
        years, so the main last year keeps the cores it needs).
    proof_options (E30): HiGHS options set on proof-phase leaves only (those launched with the incumbent cutoff), e.g.
        {"mip_heuristic_effort": 0.0} once the schedule search is LNS's job.
    lns_first (E24): with an incumbent in hand, every worker runs LNS for this many seconds before the ramp-up.
    primal_options (E39): HiGHS options for leaves launched without the incumbent cutoff (the early, schedule-finding
        ones), e.g. {"mip_heuristic_effort": 0.3}.
    root_extend (E43): a sliced leaf that comes back still in HiGHS's root node (0 nodes) is requeued whole with a 4x
        longer slice instead of re-split: its children would only restart the same root work.
    lns_max_size (E39): the cap on the number of projects an LNS neighbourhood frees (sizes adapt between 12 and it).
    lns_wait_incumbent (E39): without an incumbent, the LNS workers join the tree until the first schedule appears.
    tree_pulse (E73): solve the tree's LPs (ramp-up, strong branching, re-splits) on the pulse twin of a step model
        (see pulse_twin): the same bounds for a fraction of the LP work. Ignored with the pulse encoding, and with
        cut_rounds (those rows are written for the model's own columns). layer_cuts are separated on the twin and
        written for both encodings (R5).
    tree_basis (E76): every tree LP starts from its parent's optimal basis, which travels with the task, instead of
        from the last LP the worker solved (some other part of the tree; cold for a worker's first LP).
    lazy_rampup (E72): with cold_seed, hold the ramp-up back while the schedule is further than lazy_rampup x rel_gap
        from the root LP bound; until then the tree's workers run LNS too, in one-second turns. If the root bound alone
        certifies the schedule the tree is never built. The hold also ends when the schedule has not improved for 5 s.
        0 = start the ramp-up at once.
    lns_cross (E71): LNS adds a crossover neighbourhood over the last `lns_cross` improving schedules (see _lns_task;
        0 = off).
    lns_sub_gap (E70): LNS sub-MIPs stop at this share of the remaining gap instead of at optimality (see _lns_task).
    lns_merge (E69): LNS replays a late win on top of the current incumbent instead of discarding it (see _lns_task).
    cold_seed (E68): without an incumbent, build one in milliseconds (heuristics.construct.quick_seed, no LP) while
        the pool spawns. LNS then starts at once, whatever lns_after_rampup says, and the ramp-up prunes against the
        live incumbent, so it ends as soon as the schedule is within rel_gap of every open node. The stored cold
        preset runs all had a sufficient bound when their ramp-up ended and then waited for the schedule.
    lp_dives (P7, E79): without an incumbent, build schedules from this many LP dives on the pulse twin before the
        ramp-up: the first by the master while the pool spawns, the others on the workers, ahead of the LNS tasks. The
        ramp-up waits for them (idle work meanwhile) and never starts if a dive is within rel_gap of the root bound.
        As with cold_seed, LNS then starts at once and the ramp-up prunes against the live incumbent. 0 = off.
    lns_refill (P13, E86): with lns_restart, while LNS is stalled and no such schedule is waiting, new leaves run without
        the cutoff so that they report one. Without it LNS changes places once or twice and then stays.
    dive_tree (P12, E85): with lp_dives, start the ramp-up right after the master's own dive instead of after the last
        one. The LNS workers make the other dives, each going on to LNS when none is left, and the tree keeps its own
        workers. The ramp-up prunes against the live incumbent, so a dive that certifies still ends it at once.
    lns_restart (P11, E84): change the schedule LNS works on when it stalls: when this many seconds gained less than a
        tenth of what the schedule still lacks for the certificate. LNS then moves to the best schedule the leaves have
        found that was not good enough to be the incumbent, and returns to the best one if it stalls there too or as
        soon as it gets ahead. With lp_dives, cutoff_after then counts from the end of the ramp-up: a leaf with a cutoff
        reports only schedules better than the incumbent. The incumbent itself is never given up. 0 = off.
    lns_stay (P17, E92): with lns_restart, a stall of the second search sends LNS back to the best schedule only if that
        one has gained at least 0.01% since LNS stalled on it; otherwise LNS stays where it is.
    lns_split (P18, E95): this many LNS workers form a second search from the start: they improve the best schedule the
        leaves found that was not good enough to be the incumbent, while the others improve the incumbent. The two
        share nothing until the second one takes the lead; then all of them improve its schedule. As with lns_restart,
        after lp_dives the leaves' cutoff_after counts from the end of the ramp-up. Not together with lns_restart.
    core_workers (P19, E97): this many LNS workers spend their first core_seconds in a search over the start years of the
        core_size largest projects, with the LP placing all the others anew for every move (capopt.core).
    lns_rins (E39): LNS also uses the LP-disagreement neighbourhood (see _lns_task).
    lns_alns (E20): adaptive neighbourhood selection in LNS (see _lns_task). The log totals tries/wins/seconds per kind.
    layer_cuts (E55): rounds of MIR cuts on the shortfall rows at the root (layers.mir_loop), shipped to the workers.
    mega_first (E49): the k largest projects (total spend) are branched on first wherever one is fractional: a lazy,
        LP-pruned enumeration of their start years. Soft allocation layers leave the LP bound almost unchanged because
        the LP spreads a mega-project's spend over several starts (the Jensen / lumpiness gap); fixing them early
        makes node bounds pay the lumpy shortfall.
    sb_candidates (E11): strong branching over this many candidates in the ramp-up and re-split (0 = off; -1 = auto,
        16 when the root has more than 15 fractional projects, else 4). E12: the
        child LPs run on the pool whenever at least 2 workers are outside LNS; otherwise on the master.
    leaf_cutoff: pass the shared incumbent to each leaf as HiGHS' `objective_bound`. Leaves are pruned by the interrupt
        callback either way; exp05 found the static bound can steer HiGHS' search badly.

    idle: called with the current incumbent value whenever the master is waiting on workers (one small unit of work per
    call), e.g. LP-bounding the other last years."""
    t0 = time.time() if t0 is None else t0
    for var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        # E38: spawned workers inherit this. numpy's OpenBLAS otherwise reserves per-thread buffers for every core at
        # import: 620 MB of commit per worker on this 20-thread machine (13 GB per pool), which crashed pools with
        # "the paging file is too small" while other applications held most of the memory. Workers never use BLAS.
        os.environ.setdefault(var, "1")
    workers = workers or max(1, (os.cpu_count() or 2))
    n_leaves = n_leaves or 3 * workers
    lns_workers = min(lns_workers, max(0, workers - 1))  # E37: always keep a tree worker (a preset on a small machine)
    inst = I.load(name)
    model = last_year_model(inst, L, encoding, balance)
    priority = mega_projects(inst, mega_first)
    if priority:  # E49: the tree branches on the largest projects first (lazy start-year enumeration, LP-pruned)
        model.aux["priority"] = set(priority)
    lp_model = model  # the model the tree's LPs are solved on
    if tree_pulse and encoding == "step" and not cut_rounds:
        lp_model = pulse_twin(model, balance)
    if tree_basis:
        lp_model.aux["keep_basis"] = True
    log: list[str] = []
    ctx = mp.get_context("spawn")
    lock = ctx.Lock()
    best_val = ctx.Value("d", np.inf, lock=False)
    best_starts = ctx.Array("q", inst.n, lock=False)
    stop = ctx.Value("b", 0, lock=False)
    live = ctx.Array("d", [-np.inf] * workers, lock=False)  # E1: live dual bound per worker slot
    steal = ctx.Array("b", [0] * workers, lock=False)  # E27: per-slot request to hand a running leaf back
    gbound = ctx.Value("d", -np.inf, lock=False)  # E70: this last year's live dual bound, for the LNS workers
    ring = None  # E71: the last lns_cross improving LNS schedules, and how many were pushed in all
    if lns_cross > 0 and lns_workers > 0:
        ring = (ctx.Array("q", lns_cross * inst.n, lock=False), ctx.Value("q", 0, lock=False))
    second = None  # P11: the second search's schedule (value, starts) and the turn: LNS works on it on odd turns
    if lns_restart > 0 and lns_split > 0:
        raise ValueError("lns_restart and lns_split are two ways to run a second search: use one of them")
    lns_split = min(lns_split, lns_workers - 1)  # somebody stays with the incumbent
    if lns_workers > 0 and (lns_restart > 0 or lns_split > 0):
        second = (ctx.Value("d", np.inf, lock=False), ctx.Array("q", inst.n, lock=False), ctx.Value("q", 0, lock=False),
                  (ctx.Array("q", lns_cross * inst.n, lock=False), ctx.Value("q", 0, lock=False))
                  if lns_split > 0 and lns_cross > 0 else None)
    free_slots = list(range(workers))
    census: list[tuple[float, float, int, str, int]] = []
    lns_kinds: list[list] = []  # (final bound, seconds, nodes, status, split count)
    cores: list[dict] = []  # P19: what each core search did
    late_wins = np.zeros(4, dtype=np.int64)  # E69: LNS wins, late wins, merged, thrown away
    trace: list[tuple[float, float]] = []
    if incumbent is not None:
        v = objective(inst, incumbent)
        if v < np.inf:
            best_val.value = v
            best_starts[:] = [int(s) for s in incumbent]
            trace.append((time.time() - t0, v))

    def tol() -> float:
        b = best_val.value
        return b - rel_gap * abs(b) if b < np.inf else np.inf

    closed: list[float] = []      # dual bounds of finished subtrees
    resplits = 0
    leaves: list[Node] = []
    pruned = 0
    fd, tmp = tempfile.mkstemp(suffix=".cuts.json")
    os.close(fd)
    cuts_path = Path(tmp)
    cuts_path.unlink()  # workers read it only after the master has written it
    pool = ProcessPoolExecutor(workers, mp_context=ctx, initializer=_init,
                               initargs=(best_val, best_starts, lock, stop, name, L, encoding, balance,
                                         str(cuts_path) if (cut_rounds or layer_cuts) else None, rel_gap, live,
                                         steal,
                                         proof_options, low_priority, primal_options, priority, gbound,
                                         ring, second, ctx.Value("q", 0, lock=False) if dive_tree else None,
                                         (ctx.Value("d", np.inf, lock=False), ctx.Array("q", core_size, lock=False))
                                         if core_workers > 0 else None))
    try:
        warm = [pool.submit(_noop) for _ in range(workers)]  # start spawning now; the master works meanwhile
        ready: list[float] = []  # when each start-up task finished (about when the workers came up)
        for f in warm:
            f.add_done_callback(lambda _f: ready.append(time.time()))
        if quick_seconds > 0:
            from .solve import Trace
            from .solve import solve as highs_solve
            qt = Trace()
            q0 = time.time() - t0
            r = highs_solve(model, qt, threads=1, time_limit=quick_seconds, start=incumbent, rel_gap=rel_gap, seed=seed)
            if qt.best < best_val.value:
                best_val.value = qt.best
                best_starts[:] = [int(x) for x in qt.best_starts]
            trace.extend((q0 + pt, v) for pt, v, _ in qt.points)
            log.append(f"quick try: {r.status} in {r.seconds:.2f}s")
            if r.status == "Optimal":
                closed.append(best_val.value if r.dual_bound is None else r.dual_bound)
                return _finish(best_val, best_starts, closed, trace, t0, leaves, pruned, log, resplits, rel_gap)
        # LNS starts now, from the quick try's incumbent, while the master still builds cuts and the ramp-up tree
        # (on the 233-project CPO models the ramp-up alone takes ~40 s; LNS reaches 1% within ~8 s of starting)
        lns_args = [(1000 + i + 7919 * seed, t0, 3.0, lns_big, lns_patience, lns_alns, lns_rins, lns_max_size,
                     lns_merge, lns_sub_gap, lns_cross > 0, i < lns_split) for i in range(lns_workers)]

        def start_lns() -> list:  # E37: LNS stops at the solve's time limit too
            secs = max(0.0, min(lns_seconds, time_limit - (time.time() - t0)))
            core = (core_seconds, t0 + time_limit)
            return [pool.submit(_core_lns_task, (core_size, a[0], t0, *core, i == lns_workers - 1), secs, a)
                    if i >= lns_workers - core_workers
                    else pool.submit(_lns_task, secs, *a) for i, a in enumerate(lns_args)]
        if lns_first > 0 and best_val.value < np.inf:  # E24: every worker on LNS first, then the ramp-up
            burst = [pool.submit(_lns_task, lns_first, 5000 + i + 7919 * seed, t0, 3.0, lns_big, None, lns_alns)
                     for i in range(workers)]
            wins = 0
            for f in burst:
                r = f.result()
                trace.extend(r["found"])
                wins += r["wins"]
            log.append(f"lns burst: {workers} workers x {lns_first:.0f}s, {wins} improvements, "
                       f"{time.time() - t0:.1f}s")
        seeded = False
        if cold_seed and best_val.value == np.inf:  # E68: a schedule before the pool is up
            from .heuristics.construct import quick_seed
            ts = time.time()
            st = quick_seed(inst, L)
            v = objective(inst, st) if st is not None else np.inf
            if v < np.inf:
                with lock:
                    if v < best_val.value:
                        best_val.value = v
                        best_starts[:] = [int(x) for x in st]
                trace.append((time.time() - t0, v))
                sink(trace[-1][0], v, [int(x) for x in st])
                seeded = lns_workers > 0
                log.append(f"seed schedule: objective {v:.6f}, built in {time.time() - ts:.2f}s, at "
                           f"{time.time() - t0:.1f}s")
        shipped: list = []  # cut rows for the workers' models, and for their pulse twins
        twin_rows: list = []

        def add_layer_cuts() -> None:  # E55: MIR cuts on the shortfall rows
            from .layers import mir_loop, rows_for
            bounds, rows = mir_loop(lp_model, layer_cuts)
            if lp_model is not model:  # R5: separated on the pulse twin (cheaper LPs), then written for the model too
                twin_rows.extend(rows)
                rows = rows_for(model, lp_model, rows)
                for row in rows:
                    model.builder.row(*row)
            shipped.extend(rows)
            log.append(f"shortfall MIR cuts: {len(rows)} in {len(bounds) - 1} rounds, LP {bounds[0]:.6e} -> "
                       f"{bounds[-1]:.6e}, {time.time() - t0:.1f}s")

        def ship_cuts() -> None:  # infinite bounds as +-1e300 (JSON has no inf); HiGHS reads them as infinite
            def plain(rows: list) -> list:
                return [[max(lo, -1e300), min(hi, 1e300), cols, vals] for lo, hi, cols, vals in rows]
            part = cuts_path.with_suffix(".part")
            part.write_text(json.dumps({"model": plain(shipped), "twin": plain(twin_rows)}), encoding="utf-8")
            part.replace(cuts_path)  # a task that starts now sees all of it or nothing

        layered = layer_cuts > 0 and inst.layers is not None
        root = None  # the root node, once something has solved it
        dives: list = []
        dived: list[dict] = []
        beside = lp_dives > 0 and dive_tree and lns_workers > 0 and workers - lns_workers >= 2  # P12
        if lp_dives > 0 and incumbent is None:  # P7: schedules from LP dives, the first while the pool spawns
            if layered and not cut_rounds and lp_model.encoding == "pulse":  # R5: the dives should pay the shortfall too
                add_layer_cuts()
                ship_cuts()
                layered = False
            root = _lp_node(lp_model, [])
            twin = lp_model if lp_model.encoding == "pulse" else pulse_twin(model, balance)
            plan = dive_plan(lp_dives)
            ts = time.time()
            st, lps = lp_dive(twin, _lp_solver(twin), *plan[0], stop=lambda b: time.time() - t0 > time_limit)
            v = objective(inst, st) if st is not None else np.inf
            dived.append({"objective": v, "lps": lps, "seconds": time.time() - ts})
            if v < best_val.value:
                with lock:
                    best_val.value = v
                    best_starts[:] = [int(x) for x in st]
                trace.append((time.time() - t0, v))
                sink(trace[-1][0], v, [int(x) for x in st])
            if root is not None and root.bound >= tol():  # done, perhaps before the pool is even up
                closed.append(root.bound)
                log.append(f"lp dives: the first ({lps} LPs) is {(best_val.value - root.bound) / abs(best_val.value):.2%} "
                           f"above the root bound at {time.time() - t0:.1f}s: no tree needed")
                return _finish(best_val, best_starts, closed, trace, t0, leaves, pruned, log, resplits, rel_gap)
            if not beside:
                dives = [pool.submit(_dive_task, w, d, t0, t0 + time_limit) for w, d in plan[1:]]
            seeded = lns_workers > 0
        lns_late = lns_after_rampup and not seeded
        # E39: with no incumbent yet, LNS has nothing to work on: give its workers to the tree until one exists
        lns_pending = (lns_wait_incumbent and not lns_late and not dives and best_val.value == np.inf
                       and lns_workers > 0)
        if beside and dived:  # P12: the LNS workers make the other dives first
            lns = [pool.submit(_dive_lns_task, plan[1:], t0, t0 + time_limit, lns_seconds, a) for a in lns_args]
        else:
            lns = [] if (lns_late or lns_pending) else start_lns()
        if cut_rounds:
            from .cuts import cut_row, root_loop
            bounds, cuts = root_loop(model, cut_rounds)
            shipped += [cut_row(model, c) for c in cuts]
            log.append(f"root cuts: {len(cuts)} in {len(bounds) - 1} rounds, LP {bounds[0]:.6e} -> {bounds[-1]:.6e}")
        if layered:
            add_layer_cuts()
        if cut_rounds or layered:
            ship_cuts()
        if dived and not beside:  # P7: hold the ramp-up until the dives are in, or one of them already certifies
            best_dive, open_dives = best_val.value, list(dives)
            while open_dives and time.time() - t0 < time_limit and not (cancel is not None and cancel.is_set()):
                if best_val.value < best_dive:
                    best_dive = best_val.value
                    trace.append((time.time() - t0, best_dive))
                    sink(trace[-1][0], best_dive, best_starts[:])
                if root is not None and root.bound >= tol():
                    break
                open_dives = [f for f in open_dives if not f.done()]
                if idle is not None:
                    idle(best_val.value)
                time.sleep(0.02)
            dived += [f.result() for f in dives if f.done()]
            done_dives = [d for d in dived if d["objective"] < np.inf]
            gap = (f"{(best_val.value - root.bound) / abs(best_val.value):.2%} above the root bound"
                   if root is not None and best_val.value < np.inf else "no schedule")
            log.append(f"lp dives: {len(dived)} of {lp_dives} ended, {len(done_dives)} with a schedule, "
                       f"{sum(d['lps'] for d in dived)} LPs, {sum(d['seconds'] for d in dived):.1f} worker-seconds; "
                       f"{gap} at {time.time() - t0:.1f}s")
            if root is not None and root.bound >= tol():  # certified by the root LP: nothing left for the workers
                with lock:
                    stop.value = 1
                closed.append(root.bound)
                if best_val.value < (trace[-1][1] if trace else np.inf):
                    trace.append((time.time() - t0, best_val.value))
                    sink(trace[-1][0], best_val.value, best_starts[:])
                return _finish(best_val, best_starts, closed, trace, t0, leaves, pruned, log, resplits, rel_gap)
        free = workers if (lns_late or lns_pending) else workers - lns_workers
        sb_pool = pool if free >= 2 else None  # never queue behind LNS tasks that run for minutes
        if sb_candidates < 0:  # E23 auto: 16 candidates when the root LP smears many projects (CFADS), else 4
            root = root if root is not None else _lp_node(lp_model, [])
            n_frac = root.n_frac if root is not None else 0
            sb_candidates = 16 if n_frac > 15 else 4
            log.append(f"strong branching: {sb_candidates} candidates ({n_frac} fractional projects at the root)")
        width = max(1, -(-2 * free // max(1, sb_candidates)))  # E23: about 2x the free workers in tasks per round
        # E37: prune at the target gap, not at the incumbent itself (nodes within rel_gap of it are closed anyway)
        pruned_bounds: list[float] = []
        root_splits: list[Split] = []
        if rc_fix and best_val.value < np.inf:  # E40: tighten start windows against the target cutoff
            cut = tol()
            root_splits = rc_fixings(model, cut)
            if root_splits:
                closed.append(cut)  # every schedule the fixings exclude costs at least this
                log.append(f"reduced-cost fixing: {len(root_splits)} start-window bounds at the target cutoff, "
                           f"{time.time() - t0:.1f}s")
        if root_splits:
            root = None  # it was solved without them
        if seeded and root is None and (lns_sub_gap > 0 or lazy_rampup > 0):  # E70: LNS runs through the ramp-up: tell it the root
            root = _lp_node(lp_model, list(root_splits))       # bound now
        if seeded and root is not None:
            gbound.value = root.bound
        if seeded and lazy_rampup > 0 and root is not None:  # E72: no tree until its bound is about to matter
            turns: list = []
            n_turns = wins = 0
            seen, seen_t = best_val.value, time.time()
            while time.time() - t0 < time_limit and not (cancel is not None and cancel.is_set()):
                b = best_val.value
                if b < seen:
                    seen, seen_t = b, time.time()
                    trace.append((time.time() - t0, b))
                    sink(trace[-1][0], b, best_starts[:])
                if b - root.bound <= max(1.0, lazy_rampup) * rel_gap * abs(b) or time.time() - seen_t > 5.0:
                    break
                for f in [f for f in turns if f.done()]:
                    turns.remove(f)
                    wins += f.result()["wins"]
                    trace.extend(f.result()["found"])
                while len(turns) < free:
                    turns.append(pool.submit(_lns_task, 1.0, 9000 + n_turns + 7919 * seed, t0, 3.0, lns_big, None,
                                             lns_alns, lns_rins, lns_max_size, lns_merge, lns_sub_gap, lns_cross > 0))
                    n_turns += 1
                if idle is not None:
                    idle(b)
                time.sleep(0.05)
            for f in turns:
                wins += f.result()["wins"]
                trace.extend(f.result()["found"])
            log.append(f"ramp-up held until {time.time() - t0:.1f}s: {n_turns} one-second LNS turns on the tree's "
                       f"workers, {wins} improvements; schedule "
                       f"{(best_val.value - root.bound) / abs(best_val.value):.2%} from the root bound")
        t_ramp, val_ramp = time.time(), best_val.value
        leaves, pruned = ramp_up(lp_model, n_leaves, tol if seeded else tol(), sb_candidates, sb_pool, width,
                                 pruned_bounds, deadline=t0 + time_limit, root_splits=root_splits, root=root)
        if pruned_bounds:
            closed.append(min(pruned_bounds))
        log.append(f"ramp-up: {len(leaves)} leaves, {pruned} pruned, {time.time() - t0:.1f}s")
        # where the time before the leaves went (the figure above counts from the start of the solve)
        log.append(f"ramp-up phases: tree {time.time() - t_ramp:.2f}s from {t_ramp - t0:.2f}s"
                   + (" (pulse LPs)" if lp_model is not model else "") + (" (parent basis)" if tree_basis else "")
                   + "; workers ready "
                   + (f"{min(ready) - t0:.2f}-{max(ready) - t0:.2f}s" if len(ready) == workers
                      else f"{len(ready)} of {workers} by the end"))
        if leaves:  # E70: the bound the LNS workers measure the remaining gap against (the main loop keeps it live)
            gbound.value = min(closed + [leaves[0].bound])
        if seeded and best_val.value < (trace[-1][1] if trace else np.inf):  # LNS improved the seed while the ramp-up ran
            trace.append((time.time() - t0, best_val.value))
            sink(trace[-1][0], best_val.value, best_starts[:])
        if lns_late:
            lns = start_lns()
        wait(warm)
        seq = 0
        heap: list[tuple[float, int, list[Split], float | None]] = []
        for leaf in leaves:
            heap.append((leaf.bound, seq, leaf.splits, slice_seconds)); seq += 1
        heapq.heapify(heap)
        running: dict = {}
        last_seen = best_val.value
        last_bound, bound_trace = -np.inf, []
        busy_s = cap_s = low_s = 0.0  # utilization: busy tree-worker seconds, available ones, time under half busy
        t_prev = time.time()
        stealing: set[int] = set()
        steals = 0
        groups: dict[int, dict] = {}  # E28: leaf group -> copies running, best bound so far, deadline, closed
        races = racer_wins = 0
        racers: set = set()
        root_extends = 0
        cutoff_from = time.time() if second is not None and dived else t0
        turn, since = 0, [(t_ramp, val_ramp)]  # P11: whose turn it is, and that schedule's value over time
        hungry = False  # P13: LNS has stalled and no leaf's schedule is waiting
        refills = stays = 0
        left_at = np.inf  # P17: the best schedule's value when LNS last stalled on it
        while heap or any(not groups[rv[6]]["closed"] for rv in running.values()):
            if cancel is not None and cancel.is_set():
                log.append(f"cancelled at {time.time() - t0:.1f}s")
                break
            if lns_pending and best_val.value < np.inf:  # E39: the first schedule exists: start LNS now
                lns = start_lns()
                lns_pending = False
                log.append(f"lns started on the first incumbent at {time.time() - t0:.1f}s")
            for f in [f for f in lns if f.done()]:
                lns.remove(f)
                trace.extend(f.result()["found"])
                dived += f.result().get("dives", [])
                cores += [f.result()["core"]] if "core" in f.result() else []
                log.append(f"lns: {f.result()['tries']} sub-MIPs, {f.result()['wins']} improvements")
                lns_kinds.append(f.result().get("kinds", []))
                late_wins += (f.result()["wins"], *f.result().get("late", (0, 0, 0)))
            while heap and len(running) < workers - len(lns):
                b, k, splits, sl = heapq.heappop(heap)
                if b >= tol():
                    closed.append(b); continue  # E37: the subtree's real bound (within rel_gap of the incumbent)
                remaining = time_limit - (time.time() - t0)
                if remaining <= 0:
                    closed.append(b); continue
                tl = min(remaining, sl) if sl else remaining
                slot = free_slots.pop() if free_slots else -1
                if slot >= 0:
                    steal[slot] = 0
                cut = leaf_cutoff or (cutoff_after is not None and time.time() - cutoff_from >= cutoff_after)
                cut = cut and not hungry
                fut = pool.submit(_solve_leaf, splits, max(0.5, tl), k + 7919 * seed, t0, cut, slot, b)
                running[fut] = (b, splits, sl, sl is not None and tl < remaining, slot, time.time(), k)
                groups[k] = {"members": {fut}, "bound": b, "deadline": time.time() + max(0.5, tl), "closed": False,
                             "copies": 1, "cut": cut}
            tree_workers = workers - len(lns)
            if (steal_after is not None and not heap and running and not stealing and best_val.value < np.inf
                    and len(running) <= tree_workers // 2):  # E27: idle workers and nothing queued: take a leaf back
                # (never before an incumbent exists: leaves are the main source of schedules then)
                now = time.time()
                cands = [(max(rv[0], live[rv[4]]), rv[4]) for rv in running.values()  # pinned (sl = inf): never
                         if rv[4] >= 0 and rv[2] != np.inf and now - rv[5] >= steal_after]
                if cands:
                    victim = min(cands)[1]
                    steal[victim] = 1
                    stealing.add(victim)
                    steals += 1
            if (race_after is not None and not heap and best_val.value < np.inf and free_slots
                    and len(running) < tree_workers):  # E28: an idle tree worker races the weakest open group
                now = time.time()
                cands = []
                for g, grp in groups.items():
                    if grp["closed"] or grp["copies"] >= max_racers or grp["deadline"] - now < 1.0:
                        continue
                    first = min(running[f][5] for f in grp["members"])
                    if now - first < race_after:
                        continue
                    gb = max([grp["bound"]] + [max(running[f][0], live[running[f][4]]) for f in grp["members"]
                                               if running[f][4] >= 0])
                    cands.append((gb, g))
                if cands:
                    g = min(cands)[1]
                    grp = groups[g]
                    rv = running[next(iter(grp["members"]))]
                    slot = free_slots.pop()
                    steal[slot] = 0
                    fut = pool.submit(_solve_leaf, rv[1], max(0.5, grp["deadline"] - now),
                                      g + 7919 * seed + 104729 * grp["copies"], t0, grp["cut"], slot, grp["bound"])
                    running[fut] = (rv[0], rv[1], rv[2], rv[3], slot, now, g)
                    grp["members"].add(fut)
                    grp["copies"] += 1
                    races += 1
                    racers.add(fut)
            done, _ = wait(list(running) + lns, timeout=0.05 if idle else 0.5, return_when=FIRST_COMPLETED)
            done = {f for f in done if f in running}
            now = time.time()
            dt, t_prev = now - t_prev, now
            busy_s += dt * len(running)
            cap_s += dt * tree_workers
            low_s += dt if len(running) < tree_workers / 2 else 0.0
            min_closed = min(closed) if closed else np.inf
            if idle is not None and not done:
                idle(best_val.value)
            if best_val.value < last_seen:
                last_seen = best_val.value
                trace.append((time.time() - t0, last_seen))
                sink(trace[-1][0], last_seen, best_starts[:])
            # proven bound now: finished subtrees, queued subtrees (LP bounds), running subtrees (their start bounds)
            run_bounds: dict[int, float] = {}  # per group: the best bound any running copy has proven (E28)
            for rv in running.values():
                if groups[rv[6]]["closed"]:
                    continue
                v = max(rv[0], live[rv[4]]) if rv[4] >= 0 else rv[0]
                run_bounds[rv[6]] = max(run_bounds.get(rv[6], groups[rv[6]]["bound"]), v)
            bound_now = min([min_closed] + [hb[0] for hb in heap[:1]] + list(run_bounds.values())
                            + [best_val.value])
            if bound_now > last_bound + 1e-12 * abs(bound_now):
                last_bound = bound_now
                gbound.value = bound_now
                bound_trace.append((time.time() - t0, bound_now))
                sink_bound(bound_trace[-1][0], bound_now, L)
            if lns_split > 0 and not turn and second[2].value:
                turn = int(second[2].value)
                log.append(f"lns split: the second search took the lead at {now - t0:.1f}s, {best_val.value:.6e}")
            if second is not None and lns and lns_restart > 0:
                if second[2].value != turn:  # a worker handed LNS back: the second search overtook
                    log.append(f"lns restart: the second search took the lead at {now - t0:.1f}s, "
                               f"{best_val.value:.6e}")
                    turn, since = int(second[2].value), []
                v = second[0].value if turn % 2 else best_val.value
                since.append((now, v))
                then = next((q for t, q in reversed(since) if now - t >= lns_restart), None)
                stalled = (then is not None and v < np.inf
                           and then - v < 0.1 * (v - rel_gap * abs(v) - bound_now))
                refills += lns_refill and stalled and not hungry and not turn % 2 and second[0].value == np.inf
                hungry = lns_refill and stalled and not turn % 2 and second[0].value == np.inf
                if lns_stay and stalled and turn % 2 and best_val.value > left_at - 1e-4 * abs(left_at):
                    stays, since, stalled = stays + 1, [], False  # nothing new where LNS came from: go on here
                if stalled and (turn % 2 or second[0].value < np.inf):  # never move to an empty slot
                    with lock:
                        if _turn(second, ring, turn):
                            log.append(f"lns restart: stalled at {v:.6e} after {now - t0:.1f}s, moved to "
                                       f"{best_val.value if turn % 2 else second[0].value:.6e}")
                            left_at = left_at if turn % 2 else v
                            turn, since = turn + 1, []
            for fut in done:
                b, splits, sl, sliced, slot, started, g = running.pop(fut)
                if slot >= 0:
                    live[slot] = -np.inf
                    free_slots.append(slot)
                    stealing.discard(slot)
                grp = groups[g]
                grp["members"].discard(fut)
                try:
                    r = fut.result()
                except Exception:
                    if grp["closed"] or grp["members"]:  # E28 audit B1: another copy covers this subtree
                        if grp["closed"] and not grp["members"]:
                            del groups[g]
                        continue
                    raise
                trace.extend(r["found"])
                if grp["closed"]:  # another copy already finished this subtree: this one was stopped
                    census.append((r["bound"], time.time() - started, r.get("nodes", 0), "ignored", len(splits)))
                    if not grp["members"]:
                        del groups[g]
                    continue
                census.append((r["bound"], time.time() - started, r.get("nodes", 0), r["status"], len(splits)))
                grp["bound"] = max(grp["bound"], r["bound"])
                if r["status"] in ("Optimal", "pruned", "empty", "Infeasible"):  # the subtree is finished
                    closed.append(max(r["bound"], grp["bound"]))
                    grp["closed"] = True
                    racer_wins += fut in racers  # a racing copy, not the original, finished it
                    for f in grp["members"]:  # stop the other copies (their results are ignored)
                        if running[f][4] >= 0:
                            steal[running[f][4]] = 1
                    if not grp["members"]:
                        del groups[g]
                    continue
                if grp["members"]:  # ended open, but other copies are still working on this subtree
                    continue
                del groups[g]
                r = dict(r, bound=grp["bound"])  # the best bound any copy proved for this subtree
                stolen = r["status"] == "stolen"
                # an unexpected interrupt is reopened too: only finished, pruned or globally timed-out leaves close
                reopen = stolen or r["status"] == "Interrupted by user"
                if (root_extend and r["status"] == "Time limit reached" and sliced and not reopen
                        and r.get("nodes", 1) == 0):  # E43: still in HiGHS's root: children would restart it too
                    heapq.heappush(heap, (max(b, r["bound"]), seq, splits, sl * 4)); seq += 1
                    root_extends += 1
                    continue
                if (r["status"] == "Time limit reached" and sliced) or reopen:
                    node = _lp_node(lp_model, splits)
                    if node is None:
                        closed.append(np.inf); continue
                    nxt = sl * slice_growth if sl else None
                    if not node.frac:  # LP integral yet the MIP is open: let it run to the end, pinned (sl = inf)
                        # so it can never be stolen again (E27 audit: otherwise it can be restarted forever)
                        heapq.heappush(heap, (max(b, r["bound"]), seq, splits, np.inf)); seq += 1; continue
                    resplits += 1
                    for child in _branch(lp_model, node, sb_candidates, sb_pool, tol()):
                        if child is not None:  # E1: a child keeps at least its parent's proven bound
                            heapq.heappush(heap, (max(child.bound, r["bound"]), seq, child.splits, nxt)); seq += 1
                else:
                    closed.append(r["bound"])
        stop.value = 1
        for f in dives:  # P7: whatever the last dives found (most were read when the ramp-up started)
            trace.extend(f.result()["found"])
        for f in lns:  # the tree finished first: stop and collect the LNS workers
            r = f.result()
            dived += r.get("dives", [])
            cores += [r["core"]] if "core" in r else []
            trace.extend(r["found"])
            log.append(f"lns: {r['tries']} sub-MIPs, {r['wins']} improvements")
            lns_kinds.append(r.get("kinds", []))
            late_wins += (r["wins"], *r.get("late", (0, 0, 0)))
        if lns_split > 0 and not turn:
            log.append(f"lns split: the second search stayed behind, {second[0].value:.6e} against {best_val.value:.6e}")
        if refills:
            log.append(f"lns restart: stalled {refills} times with no other schedule to move to")
        if stays:
            log.append(f"lns restart: stayed with the second search {stays} times when it stalled")
        if cores:
            log.append(f"core search: {len(cores)} workers, {sum(c['optima'] for c in cores)} local optima, "
                       f"{sum(c['lps'] for c in cores)} LPs, {sum(c['seconds'] for c in cores):.1f} worker-seconds; best "
                       f"pattern {min(c['best'] for c in cores):.6e}")
        if beside and dived:
            log.append(f"lp dives beside the tree: {len(dived)} of {lp_dives} ended, "
                       f"{sum(d['objective'] < np.inf for d in dived)} with a schedule, {sum(d['lps'] for d in dived)} "
                       f"LPs, {sum(d['seconds'] for d in dived):.1f} worker-seconds")
        if late_wins[0]:  # E69: how many improving sub-MIPs finished behind a moved incumbent
            log.append(f"lns late wins: {late_wins[1]} of {late_wins[0]} improvements finished after the incumbent "
                       f"moved; {late_wins[2]} merged into it, {late_wins[3]} thrown away")
        if lns_kinds and any(lns_kinds):  # E20: which neighbourhood kinds won
            tot = np.sum([np.array(k, dtype=float) for k in lns_kinds if k], axis=0)
            log.append("lns kinds (tries/wins/s/gain in bp): " + "; ".join(  # gain per second ranks the kinds
                f"k{i} {int(a)}/{int(b)}/{c:.0f}/{d:.1f}" for i, (a, b, c, d) in enumerate(tot)))
        if best_val.value < last_seen:
            trace.append((time.time() - t0, best_val.value))
        if cap_s > 0:
            log.append(f"tree utilization: {busy_s / cap_s:.0%} of tree-worker time busy; under half busy for "
                       f"{low_s:.0f}s; steals: {steals}; races: {races} ({racer_wins} won by a later copy)"
                       + (f"; root extensions: {root_extends}" if root_extends else ""))
        if census:  # E1: which leaves held the bound (lowest final bounds first)
            worst = sorted(census)[:5]
            log.append("leaf census (worst bounds): " + "; ".join(
                f"bound {bd:.6e} after {sec:.0f}s, {nd} nodes, {st}, depth {dp}" for bd, sec, nd, st, dp in worst))
        return _finish(best_val, best_starts, closed, trace, t0, leaves, pruned, log, resplits, rel_gap)
    finally:
        stop.value = 1
        pool.shutdown(wait=False, cancel_futures=True)  # don't wait for idle workers to exit: the result is final
        cuts_path.unlink(missing_ok=True)


def _finish(best_val, best_starts, closed, trace, t0, leaves, pruned, log, resplits, rel_gap=1e-9) -> ParallelResult:
    if resplits:
        log.append(f"re-splits: {resplits}")
    best = best_val.value
    dual = min(closed + [best])
    starts = np.array(best_starts[:], dtype=np.int64) if best < np.inf else None
    proven = dual >= (best - rel_gap * abs(best) if best < np.inf else np.inf)  # no schedule: proven if none exists
    mono, run = [], np.inf
    for t, v in sorted(trace):
        if v < run:
            run = v
            mono.append((t, v))
    return ParallelResult(best, starts, dual, proven, time.time() - t0, mono, len(leaves), pruned, log)


def _noop() -> None:
    return None
