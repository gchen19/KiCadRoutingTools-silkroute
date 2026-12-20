"""SilkRoute #220: --soft-costs regions fold into the routing ghost costs.

A corridor charges every net but its owners; a soft keep-out charges the nets
it names (all when ``applies_to`` is null). Both ride
``global_plan.add_plan_source``, so every routing-context build site prices
them; with nothing loaded the fold is the identity.

Run: .venv/bin/python -m pytest tests/test_220_soft_costs.py
(or plain ``python tests/test_220_soft_costs.py``: no pytest needed)
"""
import json
import os
import sys
import tempfile
from types import SimpleNamespace

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(TESTS_DIR)
sys.path.insert(0, os.path.join(ROOT_DIR, 'py_router'))
sys.path.insert(0, os.path.join(ROOT_DIR, 'rust_router'))

import numpy as np

import intent_costs
from global_plan import add_plan_source
from routing_config import GridRouteConfig

NETS = {1: "A", 2: "B", 3: "C"}
SQUARE = [[1.0, 1.0], [2.0, 1.0], [2.0, 2.0], [1.0, 2.0]]


def _pcb():
    return SimpleNamespace(nets={i: SimpleNamespace(name=n) for i, n in NETS.items()})


def _load(regions):
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump({"regions": regions}, f)
    try:
        return intent_costs.load(f.name, _pcb(), verbose=False)
    finally:
        os.unlink(f.name)


def _cfg(step=0.5):
    return GridRouteConfig(grid_step=step, layers=['F.Cu', 'B.Cu'])


def test_nothing_loaded_is_the_identity():
    intent_costs.clear()
    g = {7: np.zeros((1, 4), dtype=np.int64)}
    assert intent_costs.add_intent_source(g, _cfg(), 1) is g
    assert add_plan_source(None, _cfg(), 1, set()) is None


def test_rasterize_cells_layer_and_cost():
    cfg = _cfg(0.5)
    _load([{"name": "c", "kind": "corridor", "layers": ["B.Cu"],
            "polygon_mm": SQUARE, "cost_mm": 1.0, "owners": ["A"]}])
    rows = intent_costs._rows_for(cfg)[0]
    # 1.0..2.0 mm on a 0.5 grid: gx, gy in {2, 3, 4} -- boundary cells
    # included (closed test), so a centreline cannot run along the edge.
    cells = {(int(r[1]), int(r[2])) for r in rows}
    assert cells == {(gx, gy) for gx in (2, 3, 4) for gy in (2, 3, 4)}
    assert set(rows[:, 0]) == {1}                      # B.Cu is layer index 1
    assert set(rows[:, 3]) == {cfg.cell_cost(1.0)}
    assert rows.dtype == np.int32       # what the Rust batch call takes


def test_corridor_spares_its_owners_and_charges_the_rest():
    cfg = _cfg()
    _load([{"name": "c", "kind": "corridor", "layers": ["*"],
            "polygon_mm": SQUARE, "cost_mm": 2.0, "owners": ["A"]}])
    assert intent_costs.add_intent_source(None, cfg, 1) is None          # owner
    got = intent_costs.add_intent_source(None, cfg, 2)                   # B pays
    assert list(got) == [("intent", 0)]
    assert set(got[("intent", 0)][:, 0]) == {0, 1}                       # '*' = both layers


def test_corridor_still_charges_after_its_owners_are_routed():
    """SilkRoute #355: the corridor used to retire once its owners were routed,
    so a net routed later went straight through it."""
    cfg = _cfg()
    _load([{"name": "c", "kind": "corridor", "layers": ["F.Cu"],
            "polygon_mm": SQUARE, "cost_mm": 2.0, "owners": ["A"]}])
    assert list(add_plan_source(None, cfg, 2, {1})) == [("intent", 0)]   # A routed, B pays
    assert add_plan_source(None, cfg, 1, {1}) is None                    # A re-routed: free
    intent_costs.clear()


def test_keepout_charges_only_the_named_nets():
    cfg = _cfg()
    _load([{"name": "k", "kind": "keepout", "layers": ["F.Cu"],
            "polygon_mm": SQUARE, "cost_mm": 1.0, "applies_to": ["C"]},
           {"name": "all", "kind": "keepout", "layers": ["F.Cu"],
            "polygon_mm": SQUARE, "cost_mm": 1.0, "applies_to": None}])
    assert set(intent_costs.add_intent_source(None, cfg, 3)) == {("intent", 0), ("intent", 1)}
    assert set(intent_costs.add_intent_source(None, cfg, 1)) == {("intent", 1)}


def test_fold_keeps_the_incoming_ghosts_and_rides_add_plan_source():
    cfg = _cfg()
    _load([{"name": "c", "kind": "corridor", "layers": ["F.Cu"],
            "polygon_mm": SQUARE, "cost_mm": 1.0, "owners": ["A"]}])
    prior = {5: np.zeros((2, 4), dtype=np.int64)}
    got = add_plan_source(prior, cfg, 2, set())        # no global plan on cfg
    assert set(got) == {5, ("intent", 0)}
    assert 5 in prior and len(prior) == 1               # input not mutated
    intent_costs.clear()


def test_unknown_nets_are_dropped_and_bad_kind_refused():
    _load([{"name": "c", "kind": "corridor", "layers": ["F.Cu"],
            "polygon_mm": SQUARE, "cost_mm": 1.0, "owners": ["A", "NOPE"]}])
    assert intent_costs._REGIONS[0]["owners"] == frozenset({1})
    try:
        _load([{"name": "x", "kind": "wall", "polygon_mm": SQUARE}])
    except ValueError as e:
        assert "wall" in str(e)
    else:
        raise AssertionError("an unknown kind must be refused")
    intent_costs.clear()


def test_segment_charged_guards_smoothing():
    """Post-route smoothing asks segment_charged: a corridor charges its
    non-owners, a keep-out its named nets, on its own layers only."""
    _load([{"name": "c", "kind": "corridor", "layers": ["F.Cu"],
            "polygon_mm": SQUARE, "cost_mm": 1.0, "owners": ["A"]},
           {"name": "k", "kind": "keepout", "layers": ["B.Cu"],
            "polygon_mm": SQUARE, "cost_mm": 1.0, "applies_to": ["C"]}])
    through = (0.0, 1.5, 3.0, 1.5)
    past = (0.0, 3.0, 3.0, 3.0)
    assert intent_costs.segment_charged(2, "F.Cu", *through)        # B crosses A's corridor
    assert not intent_costs.segment_charged(1, "F.Cu", *through)    # the owner may
    assert not intent_costs.segment_charged(2, "F.Cu", *past)       # misses the square
    assert not intent_costs.segment_charged(2, "B.Cu", *through)    # keep-out is C's only
    assert intent_costs.segment_charged(3, "B.Cu", *through)
    intent_costs.clear()
    assert not intent_costs.segment_charged(2, "F.Cu", *through)    # nothing loaded


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
