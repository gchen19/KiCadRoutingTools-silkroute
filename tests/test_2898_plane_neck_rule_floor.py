"""route_planes' plane-tap neck floors at the fab minimum raised to the net's
design-rule track_width min (SilkRoute #2898).

`_neck_plane_segments` necked a tap that grazes foreign copper down to a flat
0.1 mm: below the 2-layer JLC fab floor (0.127 mm) and blind to a net's
`.kicad_dru` `(constraint track_width (min ...))`, so a ruled plane net could
ship KiCad track_width errors. It now floors at `_fab_track_floor` raised
through the #530 `config.track_floor` (rule resolved unconditioned and on the
segment's own layer, as #2876 does for terminal necks), and `create_plane`
hands its rules-installed config to the finalize pass.
"""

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
from route_planes import _neck_plane_segments  # noqa: E402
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


def _tap(width=0.4):
    return {'start': (0.0, 0.0), 'end': (5.0, 0.0), 'width': width,
            'layer': 'F.Cu', 'net_id': GND}


def _board(n_copper=2):
    # A fine-pitch foreign pad whose bottom edge sits 0.19 mm from the tap
    # centreline: at clearance 0.15 the tap can only be 2*(0.19-0.15-1e-4)
    # = 0.0798 wide, so every neck lands on its floor.
    pad = SimpleNamespace(global_x=2.5, global_y=0.34, size_x=0.3, size_y=0.3,
                          shape='rect', rect_rotation=0.0, layers=['F.Cu'],
                          local_clearance=0.0)
    copper = ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu'] if n_copper == 4 else ['F.Cu', 'B.Cu']
    return SimpleNamespace(pads_by_net={SIG: [pad]}, vias=[],
                           board_info=SimpleNamespace(copper_layers=copper))


class _Board(unittest.TestCase):
    def setUp(self):
        self._prev = fab_tiers.get_escalation_policy()
        fab_tiers.set_escalation_policy('board')

    def tearDown(self):
        fab_tiers.set_escalation_policy(*self._prev)

    def _neck(self, config, n_copper=2, **kw):
        segs = [_tap()]
        _neck_plane_segments(segs, _board(n_copper), 0.15, ['F.Cu', 'B.Cu'],
                             config=config, **kw)
        return segs[0]['width']


class TestPlaneNeckFloor(_Board):
    def test_no_config_floors_at_two_layer_fab_minimum(self):
        self.assertAlmostEqual(self._neck(None), 0.127)   # was 0.1

    def test_four_layer_fab_minimum(self):
        self.assertAlmostEqual(self._neck(None, n_copper=4), 0.0889)

    def test_unruled_net_floors_at_fab(self):
        self.assertAlmostEqual(self._neck(_config(None)), 0.127)

    def test_rule_min_is_the_floor(self):
        w = self._neck(_config(_Rules({(GND, None): RULE_MIN})))
        self.assertAlmostEqual(w, RULE_MIN)               # was 0.1

    def test_layer_conditioned_rule_applies_on_its_layer(self):
        self.assertAlmostEqual(self._neck(_config(_Rules({(GND, 'F.Cu'): 0.3}))), 0.3)

    def test_rule_on_another_layer_does_not_apply(self):
        self.assertAlmostEqual(self._neck(_config(_Rules({(GND, 'B.Cu'): 0.3}))), 0.127)

    def test_foreign_net_rule_does_not_apply(self):
        self.assertAlmostEqual(self._neck(_config(_Rules({(SIG, None): 0.3}))), 0.127)

    def test_neck_never_widens_a_narrow_tap(self):
        segs = [_tap(width=0.2)]
        _neck_plane_segments(segs, _board(), 0.15, ['F.Cu'],
                             config=_config(_Rules({(GND, None): RULE_MIN})))
        self.assertAlmostEqual(segs[0]['width'], 0.2)

    def test_explicit_min_width_keeps_fixed_floor(self):
        self.assertAlmostEqual(self._neck(None, min_width=0.1), 0.1)


class TestFabEscalationWaivesRule(unittest.TestCase):
    def test_fab_escalation_floors_at_fab_only(self):
        prev = fab_tiers.get_escalation_policy()
        fab_tiers.set_escalation_policy('fab')
        try:
            segs = [_tap()]
            _neck_plane_segments(segs, _board(), 0.15, ['F.Cu'],
                                 config=_config(_Rules({(GND, None): RULE_MIN})))
            self.assertAlmostEqual(segs[0]['width'], 0.127)
        finally:
            fab_tiers.set_escalation_policy(*prev)


class TestFinalizePassesConfig(unittest.TestCase):
    def test_finalize_hands_config_to_the_neck(self):
        seen = {}
        orig = route_planes._neck_plane_segments

        def spy(*a, **k):
            seen.update(k)
            raise RuntimeError('stop')
        route_planes._neck_plane_segments = spy
        try:
            cfg = _config(None)
            with self.assertRaises(RuntimeError):
                route_planes._finalize_plane_copper(
                    [], [], SimpleNamespace(vias=[], pads_by_net={}, segments=[]),
                    0.15, ['F.Cu'], 0.4, 0.1, 0.6, 0.3, 0.25, config=cfg)
            self.assertIs(seen.get('config'), cfg)
        finally:
            route_planes._neck_plane_segments = orig


if __name__ == '__main__':
    unittest.main()
