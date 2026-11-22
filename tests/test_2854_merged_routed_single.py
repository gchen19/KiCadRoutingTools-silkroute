"""A reconciled run's merged `routed_single` is the run's, not the last lap's (SilkRoute #2854).

`merge_summaries` recounted `successful` per net (#2805) but kept
`routed_single` last-wins, so `--json-out` on the UFBGA-81 fixture listed
`routed_single: []` (LAP2 recovered nothing) beside `successful: 22`. The
merged list is now every net the first pass classified plus every net a later
pass routed, minus the final failure set -- and its length is `successful`.
"""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'py_router'))
sys.path.insert(0, os.path.join(ROOT, 'tests'))

from route_summary import merge_summaries  # noqa: E402
from test_2805_nested_summary_scope import (  # noqa: E402
    LAP1, LAP2, MAIN, NESTED, STILL_OPEN)


class TestMergedRoutedSingle(unittest.TestCase):
    def test_ufbga81_routed_list_is_the_run(self):
        merged = merge_summaries([MAIN, NESTED, LAP1, LAP2])
        routed = merged['routed_single']
        self.assertEqual(merged['successful'], 22)
        self.assertEqual(len(routed), 22)               # was 0 (LAP2's [])
        self.assertEqual(len(set(routed)), len(routed))
        self.assertFalse(set(routed) & set(STILL_OPEN))
        # pass 1's nets, the lap's recoveries, the nested fold's OSC_IN, and
        # the multipoint nets the finalize closed before a lap skipped them.
        for n in MAIN['routed_single'] + ['PB9', 'PD1', 'SWCLK', 'OSC_IN',
                                          '+3V3', 'VBUS']:
            self.assertIn(n, routed)
        self.assertEqual(routed[:16], MAIN['routed_single'])   # first-seen

    def test_two_passes(self):
        first = {'successful': 5, 'failed': 2, 'failed_single': ['/A', '/B'],
                 'routed_single': ['/C', '/D', '/E', '/F', '/G'],
                 'scope': 'run'}
        sub = {'successful': 1, 'failed': 1, 'failed_single': ['/A'],
               'routed_single': ['/B'], 'scope': 'reconciliation-subset'}
        merged = merge_summaries([first, sub])
        self.assertEqual(merged['routed_single'],
                         ['/C', '/D', '/E', '/F', '/G', '/B'])
        self.assertEqual(len(merged['routed_single']), merged['successful'])

    def test_a_lap_that_breaks_a_routed_net_drops_it(self):
        first = {'successful': 2, 'failed': 1, 'failed_single': ['/A'],
                 'routed_single': ['/B', '/C'], 'scope': 'run'}
        sub = {'successful': 1, 'failed': 1, 'failed_single': ['/C'],
               'routed_single': ['/A'], 'scope': 'reconciliation-subset'}
        merged = merge_summaries([first, sub])
        self.assertEqual(merged['routed_single'], ['/B', '/A'])
        self.assertEqual(len(merged['routed_single']), merged['successful'])

    def test_aborted_and_single_keep_pass_one(self):
        self.assertEqual(merge_summaries([MAIN])['routed_single'],
                         MAIN['routed_single'])
        aborted = merge_summaries([MAIN, LAP1, LAP2], aborted=True)
        self.assertEqual(aborted['routed_single'], MAIN['routed_single'])


if __name__ == '__main__':
    unittest.main()
