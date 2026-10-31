#!/usr/bin/env python3
"""plane_escape places at ZERO clearance tolerance (SilkRoute #2313).

check_drc's primitives grade with a 5 % slack (0.01 mm at a 0.2 mm rule). The
escape pass used that grading slack as its placement test, so on
kit-dev-coldfire-xilinx_5213 it laid a 0.6 mm escape via at (197.5, 121.2),
0.1948 mm from U301 pad 82 (roundrect 0.3 x 1.475) -- clean to check_drc, a
clearance error to KiCad's exact DRC. The geometry below is that pad and via.

Run:  python3 tests/test_plane_escape_strict_2313.py
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'py_router'))
sys.path.insert(0, os.path.join(ROOT, 'py_tools'))

from kicad_parser import Pad, Via, Segment  # noqa: E402
import check_drc as drc  # noqa: E402
import plane_escape  # noqa: E402

LAYERS = ['F.Cu', 'B.Cu']
CLEAR = 0.2


def _qfp_pad():
    return Pad(component_ref='U301', pad_number='82', global_x=197.68,
               global_y=122.4225, local_x=0.0, local_y=0.0, size_x=0.3,
               size_y=1.475, shape='roundrect', layers=['F.Cu'], net_id=7,
               net_name='unconnected-(U301-E14-Pad82)', rotation=270.0,
               roundrect_rratio=0.25)


def _via(x, y=121.2):
    return Via(x=x, y=y, size=0.6, drill=0.3, layers=LAYERS, net_id=3)


def test_grader_slack_would_accept_the_graze():
    """The premise: at its default 5 % the grader passes the 5 um graze."""
    viol, _ = drc.check_pad_via_overlap(_qfp_pad(), _via(197.5), CLEAR, LAYERS)
    assert not viol
    gap = drc.point_to_pad_distance(197.5, 121.2, _qfp_pad()) - 0.3
    assert 0.194 < gap < 0.2


def test_escape_rejects_the_graze():
    assert plane_escape.PLACE_MARGIN == 0.0
    assert not plane_escape._via_clean(_via(197.5), CLEAR, 0.25, LAYERS,
                                       [_qfp_pad()], [], [])


def test_escape_accepts_one_grid_step_clear():
    """197.4 (where the fixed pass lays it) clears by 0.2 mm or more."""
    gap = drc.point_to_pad_distance(197.4, 121.2, _qfp_pad()) - 0.3
    assert gap >= CLEAR
    assert plane_escape._via_clean(_via(197.4), CLEAR, 0.25, LAYERS,
                                   [_qfp_pad()], [], [])


def test_stub_check_is_strict_too():
    """A stub 5 um inside the rule is refused (grader slack would pass it)."""
    pad = _qfp_pad()
    # Pad's left edge is x = 197.53; a 0.2 mm stub centred 0.295 mm left of it
    # sits 0.195 mm away.
    x = 197.53 - 0.1 - 0.195
    stub = Segment(start_x=x, start_y=122.0, end_x=x, end_y=122.8, width=0.2,
                   layer='F.Cu', net_id=3)
    viol, _, _ = drc.check_pad_segment_overlap(pad, stub, CLEAR, LAYERS)
    assert not viol
    assert not plane_escape._stub_clean(stub, CLEAR, LAYERS, [pad], [], [])


if __name__ == '__main__':
    for name, fn in list(globals().items()):
        if name.startswith('test_'):
            fn()
            print('ok', name)
