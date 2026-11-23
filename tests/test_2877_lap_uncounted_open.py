"""A net a lap skipped and then broke is counted failed, not dropped (SilkRoute #2877).

Measured on SilkRoute's UFBGA-81 fixture (KRT v0.22.1), about 3 runs in 8:
the last reconciliation lap printed `OSC_IN: Already fully connected` (so the
net left the lap's --nets scope), then broke it while routing the others; the
coverage gate reported it in `failed_multipoint` / `ripped_open`, and the
lap's scoped `failed` (12) left it out by construction. `merge_summaries`
took that `failed` as absolute and the recount kept OSC_IN out of
`successful` (it is open at the end), so the closing JSON_SUMMARY_MIN said
routed 19 + failed 12 for 32 nets -- OSC_IN in neither count.

The lap does not contradict itself: "Already fully connected" is the lap's
START, the coverage gate is its END. The merge now counts every net the last
pass holds open but leaves out of its own `failed`.
"""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'py_router'))

from route_summary import NESTED_SCOPE, merge_summaries, summary_min  # noqa: E402

ROUTED = ['VDDA', 'PB8', 'NRST', 'PC12', 'PD3', 'PA1', 'OSC_OUT', 'USB_DM',
          'SWDIO', 'PD12', 'PB14', 'GND', 'USB_CONN_DP', 'CC2', 'CC1',
          'USB_CONN_DM']
STILL_OPEN = ['PA5', 'PC8', 'PE8', 'PB0', 'PB13', 'PC5', 'PD2', 'PC7',
              'USB_DP', 'PE3', 'PD1', 'SWCLK']
N_NETS = 32

MAIN = {'scope': 'run', 'successful': 16, 'failed': 16,
        'routed_single': list(ROUTED),
        'failed_single': ['PB9'] + STILL_OPEN, 'open_single': [],
        'failed_multipoint': [{'net_name': '+3V3'}, {'net_name': 'VBUS'},
                              {'net_name': 'OSC_IN'}]}
NESTED = {'scope': NESTED_SCOPE, 'successful': 1, 'failed': 1,
          'routed_single': ['+3V3'], 'failed_single': [], 'open_single': [],
          'failed_multipoint': [{'net_name': 'OSC_IN'}]}
LAP1 = {'scope': 'reconciliation-subset', 'successful': 2, 'failed': 12,
        'routed_single': ['OSC_IN', 'PB9'], 'failed_single': list(STILL_OPEN),
        'open_single': [], 'failed_multipoint': []}
# Lap 2 skipped OSC_IN ("Already fully connected"), then broke it: the
# coverage gate names it, and its scoped `failed` is the 12 singles only.
LAP2 = {'scope': 'reconciliation-subset', 'successful': 0, 'failed': 12,
        'routed_single': [], 'failed_single': list(STILL_OPEN),
        'open_single': [], 'failed_multipoint': [{'net_name': 'OSC_IN'}],
        'multipoint_pads_total': 0, 'multipoint_pads_connected': 0,
        'coverage_gate_nets': ['OSC_IN'], 'ripped_open': ['OSC_IN'],
        'ripped_open_uncounted': ['OSC_IN']}


class TestLapUncountedOpen(unittest.TestCase):
    def test_ufbga81_every_net_is_counted_once(self):
        got = summary_min(merge_summaries([MAIN, NESTED, LAP1, LAP2]))
        self.assertEqual(got['routed'], 19)
        self.assertEqual(got['failed'], 13)                 # was 12
        self.assertEqual(got['routed'] + got['failed'], N_NETS)
        self.assertEqual(got['multipoint_deficit'], 1)      # the gate's weight

    def test_merged_lists_agree_with_the_counts(self):
        merged = merge_summaries([MAIN, NESTED, LAP1, LAP2])
        self.assertNotIn('OSC_IN', merged['routed_single'])
        self.assertIn('OSC_IN', {d['net_name']
                                 for d in merged['failed_multipoint']})
        self.assertEqual(len(merged['routed_single']), merged['successful'])

    def test_older_summary_with_only_the_coverage_gate_key(self):
        lap2 = {k: v for k, v in LAP2.items()
                if k not in ('ripped_open', 'ripped_open_uncounted')}
        got = summary_min(merge_summaries([MAIN, NESTED, LAP1, lap2]))
        self.assertEqual((got['routed'], got['failed']), (19, 13))

    def test_an_in_scope_multipoint_failure_is_not_counted_twice(self):
        # OSC_IN in the lap's scope: its `failed` already counts it.
        lap2 = dict(LAP2, failed=13)
        for k in ('coverage_gate_nets', 'ripped_open', 'ripped_open_uncounted'):
            lap2.pop(k)
        got = summary_min(merge_summaries([MAIN, NESTED, LAP1, lap2]))
        self.assertEqual((got['routed'], got['failed']), (19, 13))

    def test_a_nested_run_after_the_lap_that_reroutes_it_is_not_counted(self):
        late = dict(NESTED, routed_single=['OSC_IN'], failed_multipoint=[],
                    failed=0)
        got = summary_min(merge_summaries([MAIN, NESTED, LAP1, LAP2, late]))
        self.assertEqual((got['routed'], got['failed']), (20, 12))

    def test_single_and_aborted_keep_their_counters(self):
        self.assertEqual(merge_summaries([LAP2])['failed'], 12)
        merged = merge_summaries([MAIN, LAP1, LAP2], aborted=True)
        self.assertEqual((merged['successful'], merged['failed']), (16, 16))


if __name__ == '__main__':
    unittest.main()
