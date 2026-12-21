"""progress.py screen: arms against their base, and the schedule comparison for scenarios that hit the time limit."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _progress():
    spec = importlib.util.spec_from_file_location("progress", ROOT / "benchmarks" / "experiments" / "progress.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(folder, scenario, arm, seed, seconds, proven, trace, limit=90.0):
    rec = {"label": f"{scenario}__{arm}__cold__seed{seed}", "seconds": seconds, "proven": proven, "time_limit": limit,
           "reference_objective": -100.0, "trace": trace}
    (folder / f"{rec['label']}.json").write_text(json.dumps(rec), encoding="utf-8")


def test_capped_scenarios_are_compared_by_their_schedules(tmp_path, monkeypatch):
    P = _progress()
    monkeypatch.setattr(P, "CPO", tmp_path)
    out = tmp_path / "results" / "demo"
    out.mkdir(parents=True)
    for seed in (0, 1):
        _run(out, "s2000_P50", "p1_base", seed, 20.0, True, [[5.0, -90.0], [18.0, -99.5]])
        _run(out, "s2000_P50", "p1_new", seed, 10.0, True, [[4.0, -95.0], [9.0, -99.5]])
        _run(out, "s1750_P95", "p1_base", seed, 90.1, False, [[9.0, -50.0], [80.0, -97.0]])  # 3% off, never within 2%
        _run(out, "s1750_P95", "p1_new", seed, 90.1, False, [[9.0, -60.0], [30.0, -98.5], [85.0, -99.0]])
    text = P.screen(["demo"])
    lines = text.splitlines()
    timed = next(line for line in lines if line.startswith("| s1750_P95 |"))
    assert timed == "| s1750_P95 | >90.0 | >90.0 |"  # the limit in both arms: no difference visible
    second = lines[next(i for i, line in enumerate(lines) if "not always certified" in line):]
    assert "| s1750_P95 | 3.00%, - | 1.00%, 30 s |" in second
    assert not any(line.startswith("| s2000_P50 |") for line in second)  # certified everywhere: first table only


def test_no_second_table_when_every_run_is_certified(tmp_path, monkeypatch):
    P = _progress()
    monkeypatch.setattr(P, "CPO", tmp_path)
    out = tmp_path / "results" / "demo"
    out.mkdir(parents=True)
    _run(out, "s2000_P50", "p1_base", 0, 20.0, True, [[5.0, -99.0]])
    _run(out, "s2000_P50", "p1_new", 0, 10.0, True, [[4.0, -99.0]])
    assert "not always certified" not in P.screen(["demo"])


def test_run_profile_reads_the_kind_tallies_with_and_without_gains():
    P = _progress()
    old = P.run_profile({"seconds": 9.0, "log": ["L=5: lns kinds (tries/wins/s): k0 8/6/5; k1 5/4/5"]})
    assert (old["k1_tries"], old["k1_wins"], old["k1_s"], old["k1_bp"]) == (5, 4, 5, None)
    new = P.run_profile({"seconds": 9.0,
                         "log": ["L=5: lns kinds (tries/wins/s/gain in bp): k0 8/6/5/12.5; k1 5/4/5/0.0"]})
    assert (new["k0_tries"], new["k0_s"], new["k0_bp"], new["k1_bp"]) == (8, 5, 12.5, 0.0)
