"""Grand-plan progress tracking (docs/GRAND_PLAN.md, lane M): profiles of stored runs, the scoreboard history, charts.

    python benchmarks/experiments/progress.py profile <campaign> [<campaign> ...]     where each solve's time goes
    python benchmarks/experiments/progress.py runs <campaign> [...] [--cold]          one CSV row per stored run
    python benchmarks/experiments/progress.py race <campaign> [...]                   from the first schedule on
    python benchmarks/experiments/progress.py ladder <campaign> [<campaign> ...]      seconds to each certified gap
    python benchmarks/experiments/progress.py snapshot <label> --date 2026-10-17 [--presets c1,c2] [--proofs c3,c4]
           [--arms p1,p05] [--note "..."]                                             add a scoreboard snapshot
    python benchmarks/experiments/progress.py screen <campaign> [...] [--base base]   arms of a screen against base
    python benchmarks/experiments/progress.py report                                  rebuild docs/PROGRESS.md + charts
    python benchmarks/experiments/progress.py ideas [--status open,testing] [--lane P] the idea registry as a table

Campaigns are folders under private/cpo/results/ (real data, gitignored). `profile`, `runs`, `race` and `ladder` only
read stored records, so they run at any machine load. `snapshot` writes per-scenario medians (aggregates, as in EXPERIMENTS.md)
to benchmarks/progress/history.csv, which `report` turns into docs/PROGRESS.md and docs/progress/*.svg.

Preset campaigns hold runs labelled <scenario>__<arm>__<warm|cold>__seed<k>; proof campaigns hold
CPO233_<scenario>__<config>__seed<k> with a .trace.jsonl of incumbents ("obj") and global bounds ("bound").
"""
from __future__ import annotations

import csv
import json
import math
import os
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CPO = Path(os.environ.get("CAPOPT_CPO", ROOT / "private" / "cpo"))
HISTORY = ROOT / "benchmarks" / "progress" / "history.csv"
IDEAS = ROOT / "benchmarks" / "progress" / "ideas.json"
IDEA_FIELDS = ["id", "lane", "status", "tier", "option", "parent", "experiment", "title", "hypothesis", "change",
               "assumptions", "drop_rule", "result", "counter_example", "updated"]
DOC = ROOT / "docs" / "PROGRESS.md"
CHARTS = ROOT / "docs" / "progress"

# the whole stack (user, 2026-12-20): flat envelopes incl. the s1500 pair, CFADS, CFADS after debt service
SCENARIOS = ["s1500_P50", "s1500_P50high", "s1750_P50", "s1750_P95", "s2000_P50", "s2000_P50high",
             "cfads_P50", "cfads_P95", "cfadsds_P50", "cfadsds_P50high", "cfadsds_P95", "cfadsds_P95high"]
# COPT 8.0.1's logged solve times to gap 1e-5 (warm-started, single runs, solver time only; EXPERIMENTS.md, official
# KPI). They cannot be re-measured: the evaluation licence has expired.
COPT_LOGGED = {"s2000_P50high": 56.0, "s2000_P50": 108.0, "cfadsds_P50": 272.0, "cfadsds_P50high": 491.0,
               "cfadsds_P95": 433.0, "cfadsds_P95high": 1770.0}
GAPS = [1e-2, 5e-3, 1e-3, 1e-4, 3e-5, 1e-5]
PRESET_METRICS = {("cold", "p1"): "cold_1pct", ("cold", "p05"): "cold_05pct",
                  ("warm", "p1"): "warm_1pct", ("warm", "p05"): "warm_05pct"}
FIELDS = ["snapshot", "date", "metric", "scenario", "seconds", "n", "unreached", "cap", "source", "note"]
SHIFT = 10.0  # seconds, as in the primary KPI

NZTA = {"dark_blue": "#19456B", "lime": "#AFBD22", "red": "#CA4142", "taupe": "#908070", "mid_blue": "#2575AE",
        "turquoise": "#008B97", "dark_green": "#197D5D", "amber": "#CF8B2D", "plum": "#954F72", "black": "#000000",
        "taupe_text": "#736659", "grid": "#EAE5E0", "border": "#D9D3CC", "taupe_tint": "#C9C0B7"}
CATEGORICAL = ["#19456B", "#CF8B2D", "#008B97", "#954F72", "#197D5D", "#2575AE", "#908070"]


def _arg(flag: str, default: str) -> str:
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else default


def _scenario(label: str) -> str:
    return label.split("__")[0].replace("CPO233_", "")


def _records(campaign: str):
    for f in sorted((CPO / "results" / campaign).glob("*__seed*.json")):
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and "seconds" in rec:
            yield f, rec


def shifted_geomean(values: list[float], shift: float = SHIFT) -> float:
    return math.exp(sum(math.log(v + shift) for v in values) / len(values)) - shift


# ---------------------------------------------------------------------------------------------------- profile


def phase_profile(rec: dict) -> dict:
    """Where one stored solve's wall time went: the ramp-up (from the log), the first schedule, the last improvement."""
    trace = rec.get("trace") or []
    ramp = None
    for line in rec.get("log", []):
        m = re.search(r"ramp-up: .*?([\d.]+)s", line)
        if m:
            ramp = float(m.group(1))
            break
    lns = [tuple(int(x) for x in m.groups()) for line in rec.get("log", [])
           if (m := re.search(r"lns: (\d+) sub-MIPs, (\d+) improvements", line))]
    tried, won = sum(a for a, _ in lns), sum(b for _, b in lns)
    return {"seconds": rec["seconds"], "proven": bool(rec.get("proven")), "ramp": ramp,
            "first": trace[0][0] if trace else None, "last": trace[-1][0] if trace else None,
            "improvements": len(trace), "lns_tried": tried, "lns_won": won,
            "contended": bool(rec.get("load") and rec["load"].get("contended"))}


def _med(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else float("nan")


WITHIN = [0.10, 0.05, 0.02, 0.01, 0.005]  # distances from the reference objective
WHOLE = 60  # an LNS step frees at most its size cap + 15 = 60 projects: a bigger change is a schedule from a tree leaf


def run_profile(rec: dict) -> dict:
    """Lane M1: everything one stored run's record says about where its time went, as flat numbers. On top of
    `phase_profile`: the tree and worker start-up split of the ramp-up figure (runs from E73 on), the distance of the
    first schedule from the reference and the seconds until the schedule was within each WITHIN distance, sub-MIPs
    tried, won and their seconds per neighbourhood kind, late wins (E69), tree utilization, re-splits, the load tag."""
    out = phase_profile(rec)
    log, trace, ref = rec.get("log", []), rec.get("trace") or [], rec.get("reference_objective")

    def find(pattern: str):
        return next((m for line in log if (m := re.search(pattern, line))), None)

    m = find(r"ramp-up: (\d+) leaves, (\d+) pruned")
    out["leaves"], out["pruned"] = (int(m.group(1)), int(m.group(2))) if m else (None, None)
    m = find(r"ramp-up phases: tree ([\d.]+)s from ([\d.]+)s.*?workers ready (?:[\d.]+-([\d.]+)s)?")
    out["tree_s"], out["tree_from"], out["workers_ready"] = (
        (float(m.group(1)), float(m.group(2)), float(m.group(3)) if m.group(3) else None) if m else (None, None, None))
    if ref and trace:
        out["first_gap"] = (trace[0][1] - ref) / abs(ref)
        out["final_gap"] = (min(v for _, v in trace) - ref) / abs(ref)
        for q in WITHIN:
            out[f"t_{q:g}"] = next((t for t, v in trace if (v - ref) / abs(ref) <= q), None)
    m = find(r"lns kinds \(tries/wins/s[^)]*\): (.*)")
    if m:  # the gain in basis points per kind is logged from E78 on
        for i, (a, b, c, d) in enumerate(re.findall(r"k\d+ (\d+)/(\d+)/(\d+)(?:/([\d.]+))?", m.group(1))):
            out[f"k{i}_tries"], out[f"k{i}_wins"], out[f"k{i}_s"] = int(a), int(b), int(c)
            out[f"k{i}_bp"] = float(d) if d else None
    m = find(r"lns late wins: (\d+) of (\d+) .*?; (\d+) merged into it, (\d+) thrown away")
    if m:
        out["late"], out["merged"], out["thrown"] = int(m.group(1)), int(m.group(3)), int(m.group(4))
    m = find(r"tree utilization: (\d+)%")
    out["tree_busy"] = int(m.group(1)) / 100 if m else None
    m = find(r"re-splits: (\d+)")
    out["resplits"] = int(m.group(1)) if m else None
    load = rec.get("load") or {}
    out["other_cores"], out["free_gb"] = load.get("other_cores_mean"), load.get("free_gb_min")
    return out


def runs(campaigns: list[str], cold_only: bool = False) -> str:
    """One CSV row per stored run (private numbers: print or redirect under private/, never into the repo)."""
    rows = []
    for c in campaigns:
        for f, rec in _records(c):
            parts = f.stem.split("__")
            if cold_only and "cold" not in parts:
                continue
            opts = {k: v for k, v in (rec.get("options") or {}).items() if k != "seed"}
            rows.append({"campaign": c, "scenario": _scenario(f.stem), "arm": "__".join(parts[1:-1]),
                         "seed": parts[-1].replace("seed", ""), "options": json.dumps(opts, sort_keys=True),
                         **run_profile(rec)})
    cols = list(dict.fromkeys(k for r in rows for k in r))
    import io
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, lineterminator="\n")
    w.writeheader()
    w.writerows({k: (f"{v:.4g}" if isinstance(v, float) else v) for k, v in r.items()} for r in rows)
    return buf.getvalue().rstrip("\n")


def race(campaigns: list[str]) -> str:
    """The schedule race in stored cold runs, per scenario and arm (medians over seeds): when the first schedule
    appeared and how far off it was, the seconds from it until the schedule was within each distance of the reference,
    and how much of the gain made while more than 2% off came in whole-schedule steps (more than WHOLE projects changed
    between two consecutive incumbents of the master's trace: a schedule from a tree leaf, not one LNS step)."""
    rows: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for c in campaigns:
        for f, rec in _records(c):
            parts = f.stem.split("__")
            ref, trace = rec.get("reference_objective"), rec.get("trace") or []
            if "cold" not in parts or not ref or not trace:
                continue
            p = run_profile(rec)
            p["whole_share"] = None
            tf = f.with_name(f.stem + ".trace.jsonl")
            if tf.exists():
                inc = [e for e in map(json.loads, filter(str.strip, tf.read_text(encoding="utf-8").splitlines())) if "obj" in e]
                gain = whole = 0.0
                for a, b in zip(inc, inc[1:]):
                    if (a["obj"] - ref) / abs(ref) > 0.02:
                        gain += a["obj"] - b["obj"]
                        whole += (a["obj"] - b["obj"]) * (sum(x != y for x, y in zip(a["starts"], b["starts"])) > WHOLE)
                p["whole_share"] = whole / gain if gain > 0 else None
            rows[(_scenario(f.stem), "__".join(parts[1:-1]))].append(p)
    lines = ["| Scenario | Run | n | Ramp-up ends s | First schedule s | First schedule off by | "
             + " | ".join(f"to {q:.1%}" for q in WITHIN) + " | Whole-schedule share above 2% |", "|" + "---|" * (7 + len(WITHIN))]
    for (sc, arm), ps in sorted(rows.items(), key=lambda kv: (SCENARIOS.index(kv[0][0]) if kv[0][0] in SCENARIOS else 99, kv[0][1])):
        cells = []
        for q in WITHIN:
            d = [p[f"t_{q:g}"] - p["first"] if p.get(f"t_{q:g}") is not None else None for p in ps]
            miss = sum(x is None for x in d)
            cells.append("-" if miss == len(d) else f"{_med(d):.1f}" + ("*" if miss else ""))
        share = _med([p["whole_share"] for p in ps])
        lines.append(f"| {sc} | {arm} | {len(ps)} | {_med([p['ramp'] for p in ps]):.1f} | {_med([p['first'] for p in ps]):.1f} | "
                     f"{_med([p['first_gap'] for p in ps]):.0%} | " + " | ".join(cells)
                     + f" | {'-' if share != share else f'{share:.0%}'} |")
    return "\n".join(lines) + ("\n\nSeconds from the first schedule; `*` = some seeds never got there (median of the others), "
                               "`-` = none did.")


def profile(campaigns: list[str]) -> str:
    rows: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for c in campaigns:
        for f, rec in _records(c):
            parts = f.stem.split("__")
            rows[(_scenario(f.stem), "__".join(parts[1:-1]))].append(phase_profile(rec))
    lines = ["| Scenario | Run | n | Total s | Ramp-up s | First schedule s | Last improvement s | Before first | "
             "After last | LNS wins | Proven |", "|" + "---|" * 11]
    for (sc, arm), ps in sorted(rows.items()):
        tot, first, last = _med([p["seconds"] for p in ps]), _med([p["first"] for p in ps]), _med([p["last"] for p in ps])
        tried, won = sum(p["lns_tried"] for p in ps), sum(p["lns_won"] for p in ps)
        lines.append(f"| {sc} | {arm} | {len(ps)} | {tot:.1f} | {_med([p['ramp'] for p in ps]):.1f} | {first:.1f} | {last:.1f} | "
                     f"{first / tot:.0%} | {(tot - last) / tot:.0%} | {f'{won / tried:.0%}' if tried else '-'} | "
                     f"{sum(p['proven'] for p in ps)}/{len(ps)} |")
    return "\n".join(lines)


# ----------------------------------------------------------------------------------------------------- ladder


def gap_times(trace_file: Path, gaps: list[float] = GAPS) -> tuple[dict[float, float], float, float | None]:
    """Seconds at which a run's certified gap (incumbent against the global bound) first reached each level.
    Returns (hits, the time of the last event, the final gap)."""
    obj = bound = None
    hits: dict[float, float] = {}
    t = 0.0
    with open(trace_file, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            e = json.loads(line)
            t = e["t"]
            if "obj" in e:
                obj = e["obj"] if obj is None else min(obj, e["obj"])
            if "bound" in e:
                bound = e["bound"] if bound is None else max(bound, e["bound"])
            if obj is not None and bound is not None:
                gap = (obj - bound) / abs(obj)
                for g in gaps:
                    if g not in hits and gap <= g:
                        hits[g] = t
    final = None if obj is None or bound is None else (obj - bound) / abs(obj)
    return hits, t, final


def ladder_rows(campaigns: list[str]) -> dict[str, list[tuple[dict[float, float], float, float | None]]]:
    rows: dict[str, list] = defaultdict(list)
    for c in campaigns:
        for f in sorted((CPO / "results" / c).glob("*__seed*.trace.jsonl")):
            hits, end, final = gap_times(f)
            rec_file = f.with_name(f.name.replace(".trace.jsonl", ".json"))
            if rec_file.exists():  # the trace can end before the closing bound event: a proven run reached its gap
                rec = json.loads(rec_file.read_text(encoding="utf-8"))
                target = rec.get("options", {}).get("rel_gap")
                if rec.get("proven") and target is not None:
                    for g in GAPS:
                        if g >= target * 0.999:
                            hits.setdefault(g, rec["seconds"])
            rows[_scenario(f.name)].append((hits, end, final))
    return rows


def _ladder_cell(runs: list, g: float) -> tuple[float, int]:
    """Median seconds to gap g over the seeds; a seed that never got there counts at its last event time."""
    ts = [hits.get(g, end) for hits, end, _ in runs]
    return statistics.median(ts), sum(g not in hits for hits, _, _ in runs)


def ladder(campaigns: list[str]) -> str:
    rows = ladder_rows(campaigns)
    lines = ["| Scenario | n | " + " | ".join(f"{g:.0e}" for g in GAPS) + " | COPT logged (1e-5) |", "|" + "---|" * (len(GAPS) + 3)]
    for sc in sorted(rows, key=lambda s: SCENARIOS.index(s) if s in SCENARIOS else 99):
        cells = []
        for g in GAPS:
            med, miss = _ladder_cell(rows[sc], g)
            cells.append(f"{'>' if miss * 2 >= len(rows[sc]) else ''}{med:.0f}{'*' if miss else ''}")
        copt = COPT_LOGGED.get(sc)
        lines.append(f"| {sc} | {len(rows[sc])} | " + " | ".join(cells) + f" | {f'{copt:.0f}' if copt else '-'} |")
    return "\n".join(lines) + "\n\n`>` = most seeds did not reach it (time shown is the run's end); `*` = some seeds did not."


# --------------------------------------------------------------------------------------------------- snapshot


def _read_history() -> list[dict]:
    if not HISTORY.exists():
        return []
    with open(HISTORY, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _write_history(rows: list[dict]) -> None:
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    with open(HISTORY, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def snapshot(label: str) -> None:
    date, note = _arg("--date", ""), _arg("--note", "")
    presets = [c for c in _arg("--presets", "").split(",") if c]
    proofs = [c for c in _arg("--proofs", "").split(",") if c]
    arms = _arg("--arms", "p1,p05").split(",")
    new: list[dict] = []
    for c in presets:
        groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for f, rec in _records(c):
            sc, arm, mode, _ = f.stem.split("__")
            if arm in arms and (mode, arm) in PRESET_METRICS:
                groups[(PRESET_METRICS[(mode, arm)], sc)].append(rec)
        for (metric, sc), recs in sorted(groups.items()):
            ts = [r["seconds"] if r["proven"] else r["time_limit"] for r in recs]
            new.append({"metric": metric, "scenario": sc, "seconds": f"{statistics.median(ts):.2f}", "n": len(ts),
                        "unreached": sum(not r["proven"] for r in recs), "cap": f"{recs[0]['time_limit']:.0f}", "source": c})
    for c in proofs:
        for sc, runs in sorted(ladder_rows([c]).items()):
            for g in GAPS:
                if g >= 5e-3:
                    continue
                med, miss = _ladder_cell(runs, g)
                new.append({"metric": f"proof_{g:.0e}", "scenario": sc, "seconds": f"{med:.2f}", "n": len(runs),
                            "unreached": miss, "cap": "", "source": c})
    for r in new:
        r.update(snapshot=label, date=date, note=note)
    latest = {(r["metric"], r["scenario"]): r for r in new}  # a later campaign replaces an earlier one's rows
    new = list(latest.values())
    kept = [r for r in _read_history() if r["snapshot"] != label]
    _write_history(kept + new)
    print(f"{label}: {len(new)} rows -> {HISTORY}")


# ----------------------------------------------------------------------------------------------------- report


def _pivot(rows: list[dict], metric: str) -> tuple[list[str], dict[str, dict[str, dict]]]:
    snaps: list[str] = []
    table: dict[str, dict[str, dict]] = defaultdict(dict)
    for r in rows:
        if r["metric"] == metric:
            if r["snapshot"] not in snaps:
                snaps.append(r["snapshot"])
            table[r["scenario"]][r["snapshot"]] = r
    return snaps, table


def _cell(r: dict | None) -> str:
    if r is None:
        return "-"
    miss, n = int(r["unreached"]), int(r["n"])
    return f"{'>' if miss * 2 >= n else ''}{float(r['seconds']):.1f}{'*' if miss else ''}"


def _style(ax) -> None:
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(NZTA["border"])
    ax.tick_params(colors=NZTA["taupe_text"], labelsize=9)
    ax.grid(axis="y", color=NZTA["grid"], linewidth=0.8)
    ax.set_axisbelow(True)


def _save(fig, name: str) -> None:
    CHARTS.mkdir(parents=True, exist_ok=True)
    fig.savefig(CHARTS / name, format="svg", metadata={"Date": None, "Creator": None}, bbox_inches="tight")


def _charts(rows: list[dict]) -> list[str]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({"font.family": ["Arial", "DejaVu Sans"], "svg.hashsalt": "capopt", "svg.fonttype": "none"})
    made = []
    # 1. certified solve time by scenario, one bar per snapshot; a tick at half of the first snapshot
    for metric, title in (("cold_1pct", "Cold start: seconds to a schedule certified within 1%"),
                          ("cold_05pct", "Cold start: seconds to a schedule certified within 0.5%")):
        snaps, table = _pivot(rows, metric)
        scs = [s for s in SCENARIOS if s in table]
        if not scs:
            continue
        fig, ax = plt.subplots(figsize=(9.2, 3.6))
        width = 0.8 / len(snaps)
        for i, sn in enumerate(snaps):
            ys = [float(table[s][sn]["seconds"]) if sn in table[s] else 0.0 for s in scs]
            xs = [j - 0.4 + width * (i + 0.5) for j in range(len(scs))]
            ax.bar(xs, ys, width * 0.92, color=CATEGORICAL[i % len(CATEGORICAL)], label=sn)
            for x, s in zip(xs, scs):
                r = table[s].get(sn)
                if r is not None and int(r["unreached"]) * 2 >= int(r["n"]):
                    ax.text(x, float(r["seconds"]) * 0.9, "not reached", ha="center", va="top", fontsize=7,
                            color="white", rotation=90)
        for j, s in enumerate(scs):
            first = next((table[s][sn] for sn in snaps if sn in table[s]), None)
            if first is not None:
                ax.hlines(float(first["seconds"]) / 2, j - 0.42, j + 0.42, colors=NZTA["red"], linewidth=1.4,
                          label="half of the first snapshot" if j == 0 else None)
        ax.set_yscale("log")
        ax.set_xticks(range(len(scs)), scs, rotation=30, ha="right")
        ax.set_ylabel("seconds (log scale)", color=NZTA["taupe_text"], fontsize=9)
        ax.set_title(title, color=NZTA["dark_blue"], fontsize=11, loc="left", fontweight="bold")
        ax.legend(frameon=False, fontsize=8, labelcolor=NZTA["taupe_text"], ncols=3, loc="upper right")
        _style(ax)
        _save(fig, f"{metric}.svg")
        plt.close(fig)
        made.append(f"{metric}.svg")
    # 2. the gap ladder of the latest snapshot that has proof runs: seconds to each gap, with COPT's logged time
    proof = [r for r in rows if r["metric"].startswith("proof_")]
    if proof:
        latest = proof[-1]["snapshot"]
        by: dict[str, dict[float, dict]] = defaultdict(dict)
        for r in proof:
            if r["snapshot"] == latest:
                by[r["scenario"]][float(r["metric"].split("_")[1])] = r
        fig, ax = plt.subplots(figsize=(9.2, 4.0))
        for i, sc in enumerate(s for s in SCENARIOS if s in by):
            gs = sorted(by[sc], reverse=True)
            col = CATEGORICAL[i % len(CATEGORICAL)]
            ax.plot(range(len(gs)), [float(by[sc][g]["seconds"]) for g in gs], marker="o", color=col, linewidth=1.8, label=sc)
            for k, g in enumerate(gs):
                if int(by[sc][g]["unreached"]) * 2 >= int(by[sc][g]["n"]):
                    ax.plot(k, float(by[sc][g]["seconds"]), marker="o", markerfacecolor="white", color=col)
            if sc in COPT_LOGGED:
                ax.plot(len(gs) - 1 + 0.18, COPT_LOGGED[sc], marker="D", color=col, markeredgecolor=NZTA["black"],
                        markersize=7, linestyle="none")
        ax.plot([], [], marker="D", color=NZTA["taupe_tint"], markeredgecolor=NZTA["black"], linestyle="none",
                label="COPT logged time to 1e-5")
        ax.plot([], [], marker="o", markerfacecolor="white", color=NZTA["taupe"], linestyle="none", label="not reached (run end)")
        gs = sorted({g for d in by.values() for g in d}, reverse=True)
        ax.set_xticks(range(len(gs)), [f"{g:.0e}" for g in gs])
        ax.set_yscale("log")
        ax.set_xlabel("certified relative gap", color=NZTA["taupe_text"], fontsize=9)
        ax.set_ylabel("seconds (log scale)", color=NZTA["taupe_text"], fontsize=9)
        ax.set_title(f"Warm proof runs: seconds to each certified gap ({latest})", color=NZTA["dark_blue"], fontsize=11,
                     loc="left", fontweight="bold")
        ax.legend(frameon=False, fontsize=8, labelcolor=NZTA["taupe_text"], ncols=2)
        _style(ax)
        _save(fig, "gap_ladder.svg")
        plt.close(fig)
        made.append("gap_ladder.svg")
    # 3. the headline over snapshots: shifted geometric mean over the scenarios every snapshot covers
    fig, ax = plt.subplots(figsize=(9.2, 3.2))
    drew = False
    for i, (metric, name) in enumerate((("cold_1pct", "cold 1%"), ("cold_05pct", "cold 0.5%"), ("warm_05pct", "warm 0.5%"))):
        snaps, table = _pivot(rows, metric)
        common = [s for s in table if all(sn in table[s] for sn in snaps)]
        if not common or not snaps:
            continue
        ys = [shifted_geomean([float(table[s][sn]["seconds"]) for s in common]) for sn in snaps]
        ax.plot(range(len(snaps)), ys, marker="o", color=CATEGORICAL[i], linewidth=2, label=f"{name} ({len(common)} scenarios)")
        ax.set_xticks(range(len(snaps)), snaps, rotation=20, ha="right")
        drew = True
    if drew:
        ax.set_ylim(bottom=0)
        ax.set_ylabel("shifted geometric mean, s", color=NZTA["taupe_text"], fontsize=9)
        ax.set_title("Headline over time (scenarios common to every snapshot)", color=NZTA["dark_blue"], fontsize=11,
                     loc="left", fontweight="bold")
        ax.legend(frameon=False, fontsize=8, labelcolor=NZTA["taupe_text"])
        _style(ax)
        _save(fig, "headline.svg")
        made.append("headline.svg")
    plt.close(fig)
    return made


def report() -> None:
    rows = _read_history()
    snaps: list[str] = []
    meta: dict[str, dict] = {}
    for r in rows:
        if r["snapshot"] not in snaps:
            snaps.append(r["snapshot"])
            meta[r["snapshot"]] = r
    out = ["# Progress against the grand plan", "",
           "Generated by `python benchmarks/experiments/progress.py report` from `benchmarks/progress/history.csv`. "
           "Do not edit by hand. Plan: [GRAND_PLAN.md](GRAND_PLAN.md); experiments: [EXPERIMENTS.md](EXPERIMENTS.md).", "",
           "Each snapshot is a set of stored campaign runs on this 20-core machine, median over seeds. A run that did not "
           "reach its target counts at its time limit (`>` = most seeds did not reach it, `*` = some did not). "
           "COPT's logged times are fixed references: single warm-started runs, solver time only, and they cannot be "
           "re-measured.", "", "## Snapshots", "", "| Snapshot | Date | Note |", "|---|---|---|"]
    out += [f"| {sn} | {meta[sn]['date']} | {meta[sn]['note']} |" for sn in snaps]
    made = _charts(rows)
    if "headline.svg" in made:
        out += ["", "## Headline", "", "![Headline over time](progress/headline.svg)"]
    names = {"cold_1pct": "Cold start, certified within 1%", "cold_05pct": "Cold start, certified within 0.5%",
             "warm_1pct": "Warm start, certified within 1%", "warm_05pct": "Warm start, certified within 0.5%",
             "proof_1e-03": "Warm proof runs, gap 1e-3", "proof_1e-04": "Warm proof runs, gap 1e-4",
             "proof_3e-05": "Warm proof runs, gap 3e-5", "proof_1e-05": "Warm proof runs, gap 1e-5 (COPT's stopping point)"}
    for metric, title in names.items():
        msnaps, table = _pivot(rows, metric)
        if not msnaps:
            continue
        out += ["", f"## {title}", ""]
        if f"{metric}.svg" in made:
            out += [f"![{title}](progress/{metric}.svg)", ""]
        if metric == "proof_1e-05" and "gap_ladder.svg" in made:
            out += ["![Seconds to each certified gap](progress/gap_ladder.svg)", ""]
        copt = metric == "proof_1e-05"
        out += ["| Scenario | " + " | ".join(msnaps) + (" | COPT logged |" if copt else " |"),
                "|" + "---|" * (len(msnaps) + 1 + copt)]
        for sc in [s for s in SCENARIOS if s in table]:
            line = f"| {sc} | " + " | ".join(_cell(table[sc].get(sn)) for sn in msnaps)
            out.append(line + (f" | {COPT_LOGGED[sc]:.0f} |" if copt and sc in COPT_LOGGED else " | - |" if copt else " |"))
        common = [s for s in table if all(sn in table[s] for sn in msnaps)]
        if common:
            sg = [f"{shifted_geomean([float(table[s][sn]['seconds']) for s in common]):.1f}" for sn in msnaps]
            out.append(f"| **shifted geo. mean** ({len(common)} common scenarios) | " + " | ".join(sg) + (" | |" if copt else " |"))
    DOC.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")
    print(f"{DOC}: {len(snaps)} snapshots, charts: {', '.join(made) or 'none'}")


# ---------------------------------------------------------------------------------------------------- screen
def screen(campaigns: list[str], base: str = "base") -> str:
    """Arms of a screen campaign against their base arm. Arm names are `<group>_<arm>` (e.g. p05_base, p05_seed): each
    group is compared with its own `<group>_<base>`. Per scenario: median seconds over seeds, an unproven run counting
    at its time limit. Per arm: shifted geometric mean over the scenarios it shares with the base, the ratio to the
    base, the worst scenario ratio and how many scenarios got faster or slower by more than 10%.
    A scenario that some arm does not certify within the limit reads as the limit in every such arm, which hides any
    difference there. For those scenarios a second table compares the schedules instead: the median distance from
    the reference at the end of the run, and the median seconds until the schedule was within 2% of it."""
    runs: dict[str, dict[str, list[tuple[float, bool, bool]]]] = {}
    tails: dict[str, dict[str, list[tuple[float, float]]]] = {}
    for c in campaigns:
        for _f, rec in _records(c):
            sc, arm = rec["label"].split("__")[:2]
            secs = float(rec["seconds"]) if rec.get("proven") else float(rec.get("time_limit") or rec["seconds"])
            runs.setdefault(arm, {}).setdefault(sc, []).append(
                (secs, bool(rec.get("proven")), bool((rec.get("load") or {}).get("contended"))))
            trace, ref_obj = rec.get("trace") or [], rec.get("reference_objective")
            if trace and ref_obj:
                off = [(t, (v - ref_obj) / abs(ref_obj)) for t, v in trace]
                tails.setdefault(arm, {}).setdefault(sc, []).append(
                    (min(g for _, g in off), next((t for t, g in off if g <= 0.02), math.inf)))
    med = {arm: {sc: statistics.median(v[0] for v in rs) for sc, rs in by.items()} for arm, by in runs.items()}
    out = []

    def split(arm: str) -> tuple[str, str]:
        return tuple(arm.rsplit("_", 1)) if "_" in arm else ("", arm)

    for group in sorted({split(a)[0] for a in med}):
        base_arm = f"{group}_{base}" if group else base
        ref = med.get(base_arm)
        if ref is None:
            continue
        arms = [a for a in med if split(a)[0] == group]
        arms.sort(key=lambda a: (a != base_arm, a))
        scs = [sc for sc in SCENARIOS if sc in ref]
        out += [f"**{group or 'arms'}** (median seconds over seeds; > = not certified within the limit)", "",
                "| Scenario | " + " | ".join(split(a)[1] for a in arms) + " |", "|" + "---|" * (len(arms) + 1)]
        for sc in scs:
            cells = []
            for a in arms:
                rs = runs[a].get(sc)
                cells.append("-" if not rs else ("" if all(r[1] for r in rs) else ">") + f"{med[a][sc]:.1f}"
                             + ("*" if any(r[2] for r in rs) else ""))
            out.append(f"| {sc} | " + " | ".join(cells) + " |")
        geo, ratio, worst, moved = [], [], [], []
        for a in arms:
            common = [sc for sc in scs if sc in med[a]]
            g, g0 = shifted_geomean([med[a][sc] for sc in common]), shifted_geomean([ref[sc] for sc in common])
            rr = {sc: (med[a][sc] + SHIFT) / (ref[sc] + SHIFT) for sc in common}
            geo.append(f"{g:.1f}")
            ratio.append(f"{g / g0 - 1:+.0%}")
            worst.append(f"{max(rr.values()) - 1:+.0%}")
            moved.append(f"{sum(v < 0.9 for v in rr.values())} / {sum(v > 1.1 for v in rr.values())}")
        out += ["| **shifted geo. mean** | " + " | ".join(geo) + " |", "| against base | " + " | ".join(ratio) + " |",
                "| worst scenario (shifted) | " + " | ".join(worst) + " |",
                "| faster / slower by over 10% | " + " | ".join(moved) + " |", ""]
        capped = [sc for sc in scs if any(not r[1] for a in arms for r in runs[a].get(sc, []))]
        if capped and all(a in tails for a in arms):
            out += [f"**{group or 'arms'}, scenarios not always certified within the limit**: distance from the "
                    "reference at the end of the run, and seconds until within 2% of it (medians over seeds; - = never)",
                    "", "| Scenario | " + " | ".join(split(a)[1] for a in arms) + " |", "|" + "---|" * (len(arms) + 1)]
            for sc in capped:
                cells = []
                for a in arms:
                    rs = tails[a].get(sc)
                    if not rs:
                        cells.append("-")
                        continue
                    t2 = statistics.median(r[1] for r in rs)
                    cells.append(f"{statistics.median(r[0] for r in rs):.2%}, " + ("-" if t2 == math.inf else f"{t2:.0f} s"))
                out.append(f"| {sc} | " + " | ".join(cells) + " |")
            out.append("")
    n = sum(len(rs) for by in runs.values() for rs in by.values())
    bad = sum(r[2] for by in runs.values() for rs in by.values() for r in rs)
    return "\n".join(out + [f"{n} runs, {bad} load-contended (marked *)."])


# ----------------------------------------------------------------------------------------------------- ideas
def load_ideas() -> dict:
    """Lane M3: the registry (benchmarks/progress/ideas.json), checked: every idea has every field, ids are unique,
    statuses are known and parents exist."""
    reg = json.loads(IDEAS.read_text(encoding="utf-8"))
    seen: set[str] = set()
    for idea in reg["ideas"]:
        missing = [k for k in IDEA_FIELDS if k not in idea]
        if missing or set(idea) - set(IDEA_FIELDS):
            raise ValueError(f"{idea.get('id')}: fields missing {missing}, unknown {sorted(set(idea) - set(IDEA_FIELDS))}")
        if idea["id"] in seen:
            raise ValueError(f"duplicate id {idea['id']}")
        seen.add(idea["id"])
        if idea["status"] not in reg["status_values"]:
            raise ValueError(f"{idea['id']}: unknown status {idea['status']}")
    for idea in reg["ideas"]:
        if idea["parent"] is not None and idea["parent"] not in seen:
            raise ValueError(f"{idea['id']}: unknown parent {idea['parent']}")
    return reg


def ideas(status: str = "", lane: str = "") -> str:
    keep_s, keep_l = [x for x in status.split(",") if x], [x for x in lane.split(",") if x]
    rows = [i for i in load_ideas()["ideas"] if (not keep_s or i["status"] in keep_s) and (not keep_l or i["lane"] in keep_l)]
    out = ["| Id | Status | Tier | Idea | Option | Result so far | Drop if |", "|" + "---|" * 7]
    out += [f"| {i['id']} | {i['status']} | {i['tier']} | {i['title']} | {i['option'] or ''} | {i['result']} | "
            f"{i['drop_rule']} |" for i in rows]
    return "\n".join(out)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    names = [a for a in sys.argv[2:] if not a.startswith("--")]
    if cmd == "profile":
        print(profile(names))
    elif cmd == "runs":
        print(runs(names, "--cold" in sys.argv))
    elif cmd == "race":
        print(race(names))
    elif cmd == "ladder":
        print(ladder(names))
    elif cmd == "snapshot":
        snapshot(sys.argv[2])
    elif cmd == "screen":
        print(screen(names, _arg("--base", "base")))
    elif cmd == "report":
        report()
    elif cmd == "ideas":
        print(ideas(_arg("--status", ""), _arg("--lane", "")))
    else:
        print(__doc__)
