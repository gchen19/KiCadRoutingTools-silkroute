"""A sub-run inside the plane finalize is 'nested', and the merged count is the run's (SilkRoute #2805).

Measured on SilkRoute's UFBGA-81 fixture (KRT v0.22.1): the finalize's
"immediate reconnect of 2 ripped net(s)" printed a JSON_SUMMARY stamped
`scope: "run"`, and the closing JSON_SUMMARY_MIN said `routed: 0` with 22 of
32 nets routed. Two causes:

* run as a script, route.py is `__main__`; repair_planes' `from route import
  batch_route` loaded a SECOND copy of the module with its own (empty)
  summary sink and its own finalize depth, so the nested call stamped itself
  'run' and reset the run's protected-net record;
* merge_summaries took `successful` last-wins, so a reconciled run reported
  its last lap's recoveries (0) as the run's routed count.
"""

import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'py_router'))

from route_summary import NESTED_SCOPE, merge_summaries, summary_min  # noqa: E402

# The UFBGA-81 run's four summaries, cut to the keys the merge reads.
MAIN = {'scope': 'run', 'successful': 16, 'failed': 16, 'total_vias': 47,
        'routed_single': ['VDDA', 'PB8', 'NRST', 'PC12', 'PD3', 'PA1',
                          'OSC_OUT', 'USB_DM', 'SWDIO', 'PD12', 'PB14', 'GND',
                          'USB_CONN_DP', 'CC2', 'CC1', 'USB_CONN_DM'],
        'failed_single': ['PB9', 'PD1', 'PA5', 'PB13', 'PE8', 'PB0', 'PC5',
                          'PC8', 'USB_DP', 'PC7', 'PD2', 'PE3', 'SWCLK'],
        'open_single': [],
        'failed_multipoint': [{'net_name': '+3V3'}, {'net_name': 'VBUS'},
                              {'net_name': 'OSC_IN'}]}
NESTED = {'scope': NESTED_SCOPE, 'successful': 2, 'failed': 0, 'total_vias': 4,
          'routed_single': ['OSC_IN', 'PD12'], 'failed_single': [],
          'open_single': [], 'failed_multipoint': []}
STILL_OPEN = ['PA5', 'PC8', 'PE8', 'PB0', 'PB13', 'PC5', 'PD2', 'PC7',
              'USB_DP', 'PE3']
LAP1 = {'scope': 'reconciliation-subset', 'successful': 3, 'failed': 10,
        'total_vias': 4, 'routed_single': ['PB9', 'PD1', 'SWCLK'],
        'failed_single': list(STILL_OPEN), 'open_single': [],
        'failed_multipoint': []}
LAP2 = {'scope': 'reconciliation-subset', 'successful': 0, 'failed': 10,
        'total_vias': 0, 'routed_single': [], 'failed_single': list(STILL_OPEN),
        'open_single': [], 'failed_multipoint': []}


class TestMergedCount(unittest.TestCase):
    def test_ufbga81_routed_is_the_run_not_the_last_lap(self):
        got = summary_min(merge_summaries([MAIN, NESTED, LAP1, LAP2]))
        # 32 nets, 10 still open: 22 routed (was 0, LAP2's own count).
        self.assertEqual((got['routed'], got['failed']), (22, 10))
        self.assertEqual(sorted(got['failed_single']), sorted(STILL_OPEN))
        self.assertEqual(got['vias'], 55)   # nested effort counts too

    def test_nested_wins_no_state_key(self):
        # A nested summary LAST must not replace the run's failure lists.
        merged = merge_summaries([MAIN, NESTED])
        self.assertIn('PA5', merged['failed_single'])
        self.assertEqual(merged['failed'], 15)          # OSC_IN folded
        self.assertEqual(merged['successful'], 17)
        self.assertNotIn('OSC_IN', {d['net_name']
                                    for d in merged['failed_multipoint']})
        self.assertIn('OSC_IN', merged['routed_single'])

    def test_nested_failure_reopens_a_net_no_later_pass_saw(self):
        broke = dict(NESTED, routed_single=[], failed_single=['PD12'],
                     successful=0, failed=1)
        merged = merge_summaries([MAIN, broke])
        self.assertIn('PD12', merged['failed_single'])
        self.assertNotIn('PD12', merged['routed_single'])
        self.assertEqual((merged['successful'], merged['failed']), (15, 17))

    def test_a_later_pass_outranks_the_nested_fold(self):
        broke = dict(NESTED, routed_single=[], failed_single=['PB9'],
                     successful=0, failed=1)
        merged = merge_summaries([MAIN, broke, LAP1])
        self.assertIn('PB9', merged['routed_single'])   # LAP1 routed it after
        self.assertNotIn('PB9', merged['failed_single'])

    def test_two_passes_count_the_recoveries(self):
        first = {'successful': 5, 'failed': 2, 'failed_single': ['/A', '/B'],
                 'routed_single': ['/C', '/D', '/E', '/F', '/G'],
                 'scope': 'run'}
        sub = {'successful': 1, 'failed': 1, 'failed_single': ['/A'],
               'routed_single': ['/B'], 'scope': 'reconciliation-subset'}
        merged = merge_summaries([first, sub])
        self.assertEqual((merged['successful'], merged['failed']), (6, 1))

    def test_single_and_aborted_keep_their_counters(self):
        self.assertEqual(merge_summaries([MAIN])['successful'], 16)
        merged = merge_summaries([MAIN, NESTED, LAP1], aborted=True)
        self.assertEqual((merged['successful'], merged['failed']), (16, 16))

    def test_only_nested_emissions_merge_as_before(self):
        self.assertEqual(merge_summaries([NESTED])['successful'], 2)


class TestOneRunStateAcrossModuleCopies(unittest.TestCase):
    def test_main_and_imported_route_share_the_sink_and_depth(self):
        # Run route.py as `__main__` the way the CLI does, then import it as
        # `route` the way repair_planes does: both must see ONE sink and ONE
        # finalize depth.
        code = (
            "import runpy, sys\n"
            "sys.argv = ['route.py', '--help']\n"
            "g = runpy.run_path(%r, run_name='not_main')\n"
            "import route\n"
            "assert g['_SUMMARY_SINK'] is route._SUMMARY_SINK\n"
            "g['_finalize_depth'](1)\n"
            "assert route._plane_finalize_active()\n"
            "print('SHARED')\n" % os.path.join(ROOT, 'py_router', 'route.py'))
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(
            [os.path.join(ROOT, 'py_router'), ROOT]), KRT_NO_BANNER='1')
        r = subprocess.run([sys.executable, '-c', code], capture_output=True,
                           text=True, env=env, cwd=ROOT,
                           stdin=subprocess.DEVNULL)
        self.assertIn('SHARED', r.stdout, r.stdout[-600:] + r.stderr[-1200:])


if __name__ == '__main__':
    unittest.main()
