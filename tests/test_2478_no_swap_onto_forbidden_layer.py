"""SilkRoute #2478: a stub layer swap never lands on a FORBIDDEN layer.

`--layer-costs -1` documents a layer as an obstacle that through-vias may
span but that carries no routed copper. The stub swaps did not read it: on
solar_charger (4 layers, In1.Cu / In2.Cu forbidden) the multi-point
per-cluster assignment moved Freerouting's VBUS stub (In2.Cu, 2 tracks)
onto the In1.Cu GND plane -- 3 VBUS tracks, 42 mm, across a forbidden
layer. Every swap path validates through `validate_single_swap` /
`validate_swap`, so the refusal lives there; the per-cluster set cover and
the common-layer collapse also stop offering a forbidden destination.

Run: .venv/bin/python -m pytest tests/test_2478_no_swap_onto_forbidden_layer.py
"""
import os
import sys

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(TESTS_DIR)
sys.path.insert(0, os.path.join(ROOT_DIR, 'py_router'))
sys.path.insert(0, os.path.join(ROOT_DIR, 'rust_router'))

from routing_config import GridRouteConfig
from stub_layer_switching import (StubInfo, layer_is_forbidden,
                                  validate_single_swap, validate_swap)

LAYERS = ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu']


def _cfg(costs):
    return GridRouteConfig(layers=list(LAYERS), layer_costs=list(costs))


def _stub(layer='In2.Cu', net_id=8):
    return StubInfo(net_id=net_id, x=1.0, y=1.0, layer=layer, segments=[],
                    pad_x=0.0, pad_y=0.0, has_pad_via=True)


def test_layer_is_forbidden_reads_the_negative_costs():
    cfg = _cfg([1.0, -1, -1, 1.0])
    assert [layer_is_forbidden(cfg, l) for l in LAYERS] == [False, True, True, False]
    assert not layer_is_forbidden(cfg, 'In3.Cu')            # not in the stack
    assert not any(layer_is_forbidden(_cfg([]), l) for l in LAYERS)
    assert not layer_is_forbidden(GridRouteConfig(layers=list(LAYERS), layer_costs=None), 'In1.Cu')


def test_a_swap_onto_a_forbidden_layer_is_refused_before_any_geometry():
    """Refused on the cost alone (the stub carries no geometry, pcb_data is
    never read), by both the single-ended and the diff-pair validator."""
    cfg = _cfg([1.0, -1, -1, 1.0])
    ok, why = validate_single_swap(_stub(), 'In1.Cu', {}, None, cfg)
    assert not ok and 'FORBIDDEN' in why
    ok, why = validate_swap(_stub(net_id=8), _stub(net_id=9), 'In1.Cu', {}, None, cfg)
    assert not ok and 'FORBIDDEN' in why


if __name__ == '__main__':
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            fn()
            print(f"  PASS: {name}")
