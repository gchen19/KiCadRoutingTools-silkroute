#!/usr/bin/env python3
"""SilkRoute #2511: plane repair never lays copper on a FORBIDDEN layer.

`--layer-costs -1` makes a layer an obstacle that carries no routed copper.
repair_planes (the in-run plane finalize, #562) forwards those costs (#658),
but its routing config was built with GridRouteConfig's 2-layer DEFAULT
layer list. `get_layer_costs()` is sized by `config.layers`, so on a 4-layer
board it emitted 2 entries: In1.Cu read index 1 (forbidden by luck) and
In2.Cu fell off the end into the Rust router's "missing = 1.0x" default.

On solar_charger that is how a TPS61235P_SW F.Cu pour, cut in two, was
strapped through In2.Cu (7 tracks) although `--layer-costs 1.0 -1 -1 1.0`
forbids it. The stub swap guard of #2478 never saw it: no swap was involved.

The board here is that shape: an F.Cu pour cut in half by a foreign track,
one SMD pad anchoring each half, and B.Cu walled off under the cut, so the
only way across is an inner layer.

Run: .venv/bin/python tests/test_2511_plane_repair_honours_forbidden_layers.py
"""
import contextlib
import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'py_router'))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from synth import make_pad, make_seg, make_pcb, make_net
from kicad_parser import BoardInfo, Zone

SW, SIG, WALL = 1, 2, 3
LAYERS = ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu']
INNER = ('In1.Cu', 'In2.Cu')


def build(wall_bcu=True):
    bi = BoardInfo(layers={0: 'F.Cu', 1: 'In1.Cu', 2: 'In2.Cu', 31: 'B.Cu'},
                   copper_layers=list(LAYERS),
                   board_bounds=(0.0, 0.0, 40.0, 20.0))
    sw = [make_pad(SW, 10.0, 10.0, ref='U2', num='2', net_name='/SW',
                   size_x=1.0, size_y=1.0),
          make_pad(SW, 30.0, 10.0, ref='L2', num='2', net_name='/SW',
                   size_x=1.0, size_y=1.0)]
    sig = [make_pad(SIG, 20.0, 0.6, ref='U1', num='1', net_name='/SIG'),
           make_pad(SIG, 20.0, 19.4, ref='U3', num='1', net_name='/SIG')]
    segs = [make_seg(20.0, 0.6, 20.0, 19.4, layer='F.Cu', net_id=SIG, width=0.5)]
    pads = {SW: sw, SIG: sig}
    nets = {SW: make_net(SW, '/SW'), SIG: make_net(SIG, '/SIG')}
    if wall_bcu:
        wall = [make_pad(WALL, 20.0, 0.6, ref='U4', num='1', net_name='/WALL',
                         layers=('B.Cu',)),
                make_pad(WALL, 20.0, 19.4, ref='U5', num='1', net_name='/WALL',
                         layers=('B.Cu',))]
        segs.append(make_seg(20.0, 0.6, 20.0, 19.4, layer='B.Cu',
                             net_id=WALL, width=3.0))
        pads[WALL] = wall
        nets[WALL] = make_net(WALL, '/WALL')
    zones = [Zone(net_id=SW, net_name='/SW', layer='F.Cu',
                  polygon=[(0.5, 0.5), (39.5, 0.5), (39.5, 19.5), (0.5, 19.5)],
                  clearance=0.3, min_thickness=0.25, island_removal_mode=0)]
    return make_pcb(nets=nets, pads_by_net=pads, board_info=bi,
                    segments=segs, zones=zones)


def repair(pcb, layer_costs):
    from repair_planes import repair_planes
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        repair_planes('', '', ['/SW'], ['F.Cu'], pcb_data=pcb,
                      return_results=True, repair_pads=False,
                      routing_layers=list(LAYERS), layer_costs=layer_costs)
    sw_segs = [s for s in pcb.segments if s.net_id == SW]
    return sw_segs, buf.getvalue()


def _inner(segs):
    return sorted({s.layer for s in segs if s.layer in INNER})


def test_join_with_inner_layers_allowed_uses_one():
    """Control: the board is joinable, and only through an inner layer --
    so the forbidden case below is not passing vacuously."""
    segs, out = repair(build(), [1.0, 1.0, 1.0, 1.0])
    assert _inner(segs), out[-3000:]


def test_join_never_lands_on_a_forbidden_inner_layer():
    segs, out = repair(build(), [1.0, -1, -1, 1.0])
    assert _inner(segs) == [], (
        f"plane repair laid /SW copper on forbidden {_inner(segs)}:\n"
        + out[-3000:])


def test_join_through_an_allowed_outer_layer_still_routes():
    """With B.Cu open the forbidden inner layers cost nothing: the join
    goes F.Cu -> B.Cu -> F.Cu."""
    segs, out = repair(build(wall_bcu=False), [1.0, -1, -1, 1.0])
    assert _inner(segs) == [], out[-3000:]
    assert any(s.layer == 'B.Cu' for s in segs), out[-3000:]


if __name__ == '__main__':
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            try:
                fn()
                print(f"  PASS: {name}")
            except AssertionError as e:
                failed += 1
                print(f"  FAIL: {name}: {str(e)[:2000]}")
    sys.exit(1 if failed else 0)
