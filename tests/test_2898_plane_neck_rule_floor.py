"""Plane-pad tap necks floor at the fab minimum raised to the net's design-rule
track_width min (SilkRoute #2898), and they live in the route step (#2909).

#2898: route_planes' `_neck_plane_segments` necked a tap that grazes foreign
copper down to a flat 0.1 mm -- below the 2-layer JLC fab floor (0.127 mm) and
blind to a net's `.kicad_dru` `(constraint track_width (min ...))`.

#2909: since the #562 bare-pour change `create_plane` draws no tap segments, so
that neck (and the `cleanup_plane_taps_grazing` call beside it) only ever saw an
empty list, and both were removed. A plane pad's tap is laid by the route step's
pour-launch / in-run plane finalize and necked by `_neck_terminal_grazes`, so
the #2898 floor cases are pinned there: the fab floor by layer count, raised by
the #530 `config.track_floor` (rule resolved unconditioned AND on the segment's
own layer, #2876), waived by `--escalation fab`, never widening a tap.
"""

import inspect
import os
import sys
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'py_router'))
sys.path.insert(0, os.path.join(ROOT, 'py_tools'))

import fab_tiers  # noqa: E402
import route_planes  # noqa: E402
import single_ended_routing as ser  # noqa: E402
from kicad_parser import Segment  # noqa: E402
from routing_config import GridRouteConfig  # noqa: E402

GND, SIG = 1, 2
RULE_MIN = 0.25


class _Rules:
    """The slice of design_rules.DesignRules that config.track_floor reads.
    ``floors`` maps (net_id, layer) -> mm; a None layer matches every layer."""

    def __init__(self, floors):
        self.floors = floors
        self.rules = [object()]
        self.board_min = {}

    def floor(self, kind, net_id=None, layer=None, **_):
        if kind != 'track_width':
            return None
        vals = [v for (n, ly), v in self.floors.items()
                if n == net_id and (ly is None or ly == layer)]
        return max(vals) if vals else None


def _config(rules):
    cfg = GridRouteConfig(track_width=0.4, clearance=0.15, layers=['F.Cu', 'B.Cu'])
    cfg.rules = rules
    return cfg


def _board(n_copper=2):
    copper = ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu'] if n_copper == 4 else ['F.Cu', 'B.Cu']
    return SimpleNamespace(board_info=SimpleNamespace(copper_layers=copper))


class _TapNeck(unittest.TestCase):
    """A GND plane-pad tap whose terminal sits 0.19 mm (edge) from a foreign
    fine-pitch pad: at clearance 0.15 it may only be 2*(0.19-0.15-1e-4) =
    0.0798 wide, so every neck lands on its floor."""

    def setUp(self):
        self._prev = fab_tiers.get_escalation_policy()
        fab_tiers.set_escalation_policy('board')
        self._pad, self._seg = ser._seg_foreign_pad_dist, ser._seg_foreign_seg_dist
        ser._seg_foreign_pad_dist = lambda *a, **k: 0.19
        ser._seg_foreign_seg_dist = lambda *a, **k: 1e9   # no foreign tracks/vias

    def tearDown(self):
        ser._seg_foreign_pad_dist, ser._seg_foreign_seg_dist = self._pad, self._seg
        fab_tiers.set_escalation_policy(*self._prev)

    def _neck(self, rules=None, n_copper=2, width=0.4):
        s = Segment(start_x=0.0, start_y=0.0, end_x=5.0, end_y=0.0,
                    width=width, layer='F.Cu', net_id=GND)
        ser._neck_terminal_grazes([s], [(0.0, 0.0)], _board(n_copper), GND,
                                  _config(rules))
        return s.width


class TestPlaneTapNeckFloor(_TapNeck):
    def test_unruled_net_floors_at_two_layer_fab_minimum(self):
        self.assertAlmostEqual(self._neck(), 0.127)          # #2898: was 0.1

    def test_four_layer_fab_minimum(self):
        self.assertAlmostEqual(self._neck(n_copper=4), 0.0889)

    def test_rule_min_is_the_floor(self):
        self.assertAlmostEqual(self._neck(_Rules({(GND, None): RULE_MIN})), RULE_MIN)

    def test_layer_conditioned_rule_applies_on_its_layer(self):
        self.assertAlmostEqual(self._neck(_Rules({(GND, 'F.Cu'): 0.3})), 0.3)

    def test_rule_on_another_layer_does_not_apply(self):
        self.assertAlmostEqual(self._neck(_Rules({(GND, 'B.Cu'): 0.3})), 0.127)

    def test_foreign_net_rule_does_not_apply(self):
        self.assertAlmostEqual(self._neck(_Rules({(SIG, None): 0.3})), 0.127)

    def test_neck_never_widens_a_narrow_tap(self):
        self.assertAlmostEqual(
            self._neck(_Rules({(GND, None): RULE_MIN}), width=0.2), 0.2)

    def test_fab_escalation_floors_at_fab_only(self):
        fab_tiers.set_escalation_policy('fab')
        self.assertAlmostEqual(self._neck(_Rules({(GND, None): RULE_MIN})), 0.127)


class TestPlaneFinalizeDrawsNoTaps(unittest.TestCase):
    """#2909: the dead tap neck / graze prune are gone from the plane finalize.
    If tap drawing comes back to create_plane, these go red, as a prompt to
    neck the new taps at the rule floor (above) rather than ship them raw."""

    def test_dead_plane_tap_neck_is_removed(self):
        self.assertFalse(hasattr(route_planes, '_neck_plane_segments'))
        self.assertFalse(hasattr(route_planes, '_plane_neck_floor'))
        src = inspect.getsource(route_planes._finalize_plane_copper)
        self.assertNotIn('cleanup_plane_taps_grazing(', src)

    def test_create_plane_only_ever_extends_an_empty_tap_list(self):
        src = inspect.getsource(route_planes.create_plane)
        # the one writer of the tap list, fed by a per-net list nothing appends to
        self.assertEqual(src.count('all_new_segments.extend('), 1)
        self.assertEqual(src.count('all_new_segments.append('), 0)
        self.assertEqual(src.count('new_segments.append('), 0)


if __name__ == '__main__':
    unittest.main()
