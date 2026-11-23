"""The width neck never narrows a track below its net's design-rule minimum (SilkRoute #2860).

`neck_wide_segments_grazing_pads` narrowed every wide segment that grazed a
foreign pad's bounding circle to the LAYER default (the board Default class,
0.2 mm). On an impedance board the net's own `.kicad_dru` rule says
`(constraint track_width (min 0.35mm))`, so the neck traded a conservative
graze for a certain KiCad `track_width` error: 8 of them on SilkRoute's #2641
board (RF_FEED 0.35, USB_D+/- 0.266). The neck width is now the layer default
raised to the net's rule floor (`config.rules.floor('track_width', ...)`).
"""

import os
import sys
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'py_router'))

from kicad_parser import Segment  # noqa: E402
from pcb_modification import (  # noqa: E402
    _rule_track_width_floor, neck_wide_segments_grazing_pads)
from routing_config import GridRouteConfig  # noqa: E402

RF, GND = 1, 2


class _Rules:
    """The slice of design_rules.DesignRules the neck reads."""

    def __init__(self, floors):
        self.floors = floors
        self.board_min = {'min_clearance': 0.0}

    def floor(self, kind, net_id=None, layer=None, **_):
        assert kind == 'track_width'
        return self.floors.get(net_id)


def _board():
    # one foreign (GND) pad 0.55 mm from a 0.35 mm RF track's centreline: at
    # 0.35 the edge gap is 0.55-0.25-0.175 = 0.125 < 0.15 (a graze); at the
    # 0.2 default it is 0.2 >= 0.15, so the old neck narrowed it.
    pad = SimpleNamespace(net_id=GND, global_x=5.0, global_y=0.55,
                          size_x=0.5, size_y=0.5, layers=['F.Cu'],
                          local_clearance=None)
    pcb = SimpleNamespace(footprints={'U1': SimpleNamespace(pads=[pad])})
    seg = Segment(start_x=0.0, start_y=0.0, end_x=10.0, end_y=0.0,
                  width=0.35, layer='F.Cu', net_id=RF)
    return pcb, seg


def _config(rules):
    cfg = GridRouteConfig(track_width=0.2, clearance=0.15, layers=['F.Cu', 'B.Cu'])
    cfg.rules = rules
    return cfg


class TestNeckRespectsRuleFloor(unittest.TestCase):
    def test_no_rules_necks_to_the_layer_default(self):
        pcb, seg = _board()
        n = neck_wide_segments_grazing_pads([{'new_segments': [seg]}], pcb, _config(None))
        self.assertEqual(n, 1)
        self.assertAlmostEqual(seg.width, 0.2)

    def test_rule_min_at_the_drawn_width_leaves_the_track_alone(self):
        pcb, seg = _board()
        cfg = _config(_Rules({RF: 0.35}))
        n = neck_wide_segments_grazing_pads([{'new_segments': [seg]}], pcb, cfg)
        self.assertEqual(n, 0)                       # was 1, necked to 0.2
        self.assertAlmostEqual(seg.width, 0.35)

    def test_rule_min_between_default_and_drawn_necks_to_the_min(self):
        pcb, seg = _board()
        seg.width = 0.4                              # 0.55-0.25-0.2 = 0.10 graze
        cfg = _config(_Rules({RF: 0.26}))            # 0.55-0.25-0.13 = 0.17 clears
        n = neck_wide_segments_grazing_pads([{'new_segments': [seg]}], pcb, cfg)
        self.assertEqual(n, 1)
        self.assertAlmostEqual(seg.width, 0.26)

    def test_floor_helper_degrades_to_zero(self):
        self.assertEqual(_rule_track_width_floor(_config(None), RF, 'F.Cu'), 0.0)
        self.assertEqual(_rule_track_width_floor(_config(_Rules({})), RF, 'F.Cu'), 0.0)

        class _Boom(_Rules):
            def floor(self, *a, **k):
                raise ValueError('unresolvable')
        self.assertEqual(_rule_track_width_floor(_config(_Boom({})), RF, 'F.Cu'), 0.0)


if __name__ == '__main__':
    unittest.main()
