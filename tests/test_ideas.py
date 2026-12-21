"""Grand plan, lane M3: the idea registry stays well-formed, and the options it names exist on `solve`."""
import importlib.util
import inspect
from pathlib import Path

from capopt import solver

ROOT = Path(__file__).resolve().parents[1]


def _progress():
    spec = importlib.util.spec_from_file_location("progress", ROOT / "benchmarks" / "experiments" / "progress.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_registry_is_well_formed():
    reg = _progress().load_ideas()
    assert len(reg["ideas"]) >= 30
    assert all(i["title"] and i["result"] for i in reg["ideas"])
    assert all(i["tier"] in (0, 1, 2, 3) for i in reg["ideas"])


def test_options_named_in_the_registry_exist_on_solve():
    params = set(inspect.signature(solver.solve).parameters)
    named = {i["option"] for i in _progress().load_ideas()["ideas"] if i["option"]}
    assert named <= params, sorted(named - params)


def test_ideas_table_filters_by_status_and_lane():
    prog = _progress()
    table = prog.ideas("open,testing", "P")
    rows = [line for line in table.splitlines()[2:]]
    assert rows and all("| open |" in r or "| testing |" in r for r in rows)
    assert "| D1 |" not in table
