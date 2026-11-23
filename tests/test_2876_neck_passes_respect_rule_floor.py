"""KRT's other neck passes never narrow below the net's design-rule minimum (SilkRoute #2876).

#2860 floored the post-route width neck (`neck_wide_segments_grazing_pads`) at
`config.rules.floor('track_width', net, layer)`. Three more sites narrowed a
track without that floor:

* `diff_pair_routing._neck_pair_partner_grazes` floored at the bare fab
  minimum (`_fab_track_floor`, 0.127 mm on 2 layers), so a USB pair under
  `(constraint track_width (min 0.266mm))` necked against its partner shipped
  KiCad track_width errors;
* `single_ended_routing._neck_terminal_grazes` resolved the #530 floor with
  ``layer=None``, so a LAYER-conditioned rule (`(layer F.Cu)` /
  `L == 'F.Cu'`) never raised it;
* `single_ended_routing._neck_width_for_net` (routing-time neck-down) returned
  the layer / nominal width with no rule floor at all.

Each now floors at the net's rule min (rescue necks via the #530
`config.track_floor`, which honours `--escalation`; the design neck-down
always, like #2860).
"""

import os
import sys
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'py_router'))

import fab_tiers  # noqa: E402
import single_ended_routing as ser  # noqa: E402
from diff_pair_routing import _neck_pair_partner_grazes  # noqa: E402
from kicad_parser import Segment  # noqa: E402
from routing_config import GridRouteConfig  # noqa: E402

P, N, SIG = 1, 2, 3
USB_MIN = 0.266


class _Rules:
    """The slice of design_rules.DesignRules the floors read.

    ``floors`` maps (net_id, layer) -> mm; a ``None`` layer key is a rule with
    no layer condition, matched on every layer."""

    def __init__(self, floors):
        self.floors = floors
        self.rules = [object()]          # rule_floors() needs a non-empty rule set
        self.board_min = {}

    def floor(self, kind, net_id=None, layer=None, **_):
        if kind != 'track_width':
            return None
        vals = [v for (n, ly), v in self.floors.items()
                if n == net_id and (ly is None or ly == layer)]
        return max(vals) if vals else None


def _config(rules):
    cfg = GridRouteConfig(track_width=0.2, clearance=0.15, layers=['F.Cu', 'B.Cu'])
    cfg.rules = rules
    return cfg


class _BoardEscalation(unittest.TestCase):
    """SilkRoute drives KRT with ``--escalation board`` (KRT's own default is
    ``fab``, under which board/rule floors are deliberately waived)."""

    def setUp(self):
        self._prev = fab_tiers.get_escalation_policy()
        fab_tiers.set_escalation_policy('board')

    def tearDown(self):
        fab_tiers.set_escalation_policy(*self._prev)


class TestPairPartnerNeck(_BoardEscalation):
    def _pair(self):
        # P and N 0.35 mm apart c-c at 0.3 mm: a 0.05 mm gap, far inside 0.15.
        p = Segment(start_x=0.0, start_y=0.0, end_x=5.0, end_y=0.0,
                    width=0.3, layer='F.Cu', net_id=P)
        n = Segment(start_x=0.0, start_y=0.35, end_x=5.0, end_y=0.35,
                    width=0.3, layer='F.Cu', net_id=N)
        return p, n

    def test_no_rules_necks_to_the_fab_floor(self):
        p, n = self._pair()
        _neck_pair_partner_grazes([p], [n], _config(None), SimpleNamespace())
        self.assertAlmostEqual(p.width, 0.127)       # 2-layer JLC fab floor

    def test_rule_min_floors_both_polarities(self):
        p, n = self._pair()
        cfg = _config(_Rules({(P, None): USB_MIN, (N, None): USB_MIN}))
        necked, hard = _neck_pair_partner_grazes([p], [n], cfg, SimpleNamespace())
        # was P 0.127 / N 0.2726: a certain KiCad track_width error on P
        self.assertGreaterEqual(p.width, USB_MIN - 1e-9)
        self.assertGreaterEqual(n.width, USB_MIN - 1e-9)
        # the gap still cannot clear at the rule width: reported, not shipped
        self.assertTrue(hard)


class TestTerminalNeckLayerRule(_BoardEscalation):
    def setUp(self):
        super().setUp()
        self._pad, self._seg = ser._seg_foreign_pad_dist, ser._seg_foreign_seg_dist
        ser._seg_foreign_pad_dist = lambda *a, **k: 0.25   # a foreign pad edge 0.25 away
        ser._seg_foreign_seg_dist = lambda *a, **k: 1e9    # no foreign tracks

    def tearDown(self):
        ser._seg_foreign_pad_dist, ser._seg_foreign_seg_dist = self._pad, self._seg
        super().tearDown()

    def _neck(self, rules):
        s = Segment(start_x=0.0, start_y=0.0, end_x=1.0, end_y=0.0,
                    width=0.4, layer='F.Cu', net_id=SIG)
        necked, hard = ser._neck_terminal_grazes([s], [(0.0, 0.0)], SimpleNamespace(),
                                                 SIG, _config(rules))
        return s, necked, hard

    def test_unruled_net_necks_to_clear(self):
        s, necked, _ = self._neck(None)
        self.assertEqual(necked, 1)
        self.assertAlmostEqual(s.width, 0.1998)      # 2*(0.25-0.15-1e-4)

    def test_layer_conditioned_rule_min_is_the_floor(self):
        s, necked, _ = self._neck(_Rules({(SIG, 'F.Cu'): 0.3}))
        self.assertEqual(necked, 1)
        self.assertAlmostEqual(s.width, 0.3)         # was 0.1998 (layer=None lookup)

    def test_rule_on_another_layer_does_not_apply(self):
        s, _, _ = self._neck(_Rules({(SIG, 'B.Cu'): 0.3}))
        self.assertAlmostEqual(s.width, 0.1998)


class TestNeckWidthForNet(unittest.TestCase):
    def test_no_rules_is_the_nominal_width(self):
        self.assertAlmostEqual(ser._neck_width_for_net(_config(None), SIG, 'F.Cu'), 0.2)

    def test_rule_min_raises_the_neck_width(self):
        cfg = _config(_Rules({(SIG, None): USB_MIN}))
        self.assertAlmostEqual(ser._neck_width_for_net(cfg, SIG, 'F.Cu'), USB_MIN)

    def test_rule_min_below_the_neck_width_changes_nothing(self):
        cfg = _config(_Rules({(SIG, None): 0.1}))
        self.assertAlmostEqual(ser._neck_width_for_net(cfg, SIG, 'F.Cu'), 0.2)


if __name__ == '__main__':
    unittest.main()
