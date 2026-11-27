"""SilkRoute #3024: the channel engine must keep --clearance to the BGA's OWN balls.

The channel engine's pad guards (#123) look only at OTHER components' pads.
On a 0.8 mm pitch array with 0.5 mm balls the gap between two ball rows is
0.3 mm, and a 0.2 mm track at 0.15 mm clearance needs 0.5 mm -- yet the engine
laid its channel runs there on the balls' own layer, about 0.05 mm from the
neighbouring balls, and counted every one of them as escaped. Both engine
comparisons (channel vs under-pad, #288; single pass vs escape priority, #129)
read those counts, so a grazing channel result beat a clean under-pad one:
SilkRoute fixture a shipped 26 of 35 escapes instead of 33.

The board here is synthetic: a 6x6, 0.8 mm pitch BGA whose 36 balls each have
a partner pad on a far connector, fanned out at 0.2 / 0.15. Each test grades
the written board with check_drc at the clearance the run was given.

    pytest tests/test_3024_channel_own_ball_clearance.py
"""
import json
import os
import subprocess
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'py_router'))
sys.path.insert(0, os.path.join(ROOT, 'py_tools'))

PITCH = 0.8
N = 6
BALL = 0.5
CX, CY = 100.0, 100.0
# The fanout CLI needs the router's own deps (shapely, the rust core); a
# checkout's provisioned .venv carries them when the test runner does not.
_VENV_PY = os.path.join(ROOT, '.venv', 'bin', 'python')
PY = _VENV_PY if os.path.exists(_VENV_PY) else sys.executable


def _board_text():
    rows = 'ABCDEF'
    nets = [f'S{i}' for i in range(N * N)]
    out = ['(kicad_pcb', '\t(version 20241229)', '\t(generator "test")',
           '\t(general (thickness 1.6))', '\t(paper "A4")',
           '\t(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))',
           '\t(setup (pad_to_mask_clearance 0))', '\t(net 0 "")']
    out += [f'\t(net {i + 1} "{n}")' for i, n in enumerate(nets)]
    out.append(f'\t(footprint "Package_BGA:TEST_6x6_P0.8mm" (layer "F.Cu") '
               f'(at {CX} {CY})')
    out.append('\t\t(property "Reference" "U1" (at 0 0) (layer "F.SilkS"))')
    for r in range(N):
        for c in range(N):
            k = r * N + c
            x = (c - (N - 1) / 2) * PITCH
            y = (r - (N - 1) / 2) * PITCH
            out.append(f'\t\t(pad "{rows[r]}{c + 1}" smd circle (at {x:.4f} {y:.4f}) '
                       f'(size {BALL} {BALL}) (layers "F.Cu" "F.Paste" "F.Mask") '
                       f'(net {k + 1} "{nets[k]}"))')
    out.append('\t)')
    out.append(f'\t(footprint "Conn:TEST_1x36" (layer "F.Cu") (at {CX} {CY + 15})')
    out.append('\t\t(property "Reference" "J1" (at 0 0) (layer "F.SilkS"))')
    for k in range(N * N):
        x = (k - (N * N - 1) / 2) * 1.0
        out.append(f'\t\t(pad "{k + 1}" smd rect (at {x:.4f} 0) (size 0.6 1.2) '
                   f'(layers "F.Cu" "F.Paste" "F.Mask") (net {k + 1} "{nets[k]}"))')
    out.append('\t)')
    x0, y0, x1, y1 = CX - 25, CY - 10, CX + 25, CY + 20
    for a, b in (((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)),
                 ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))):
        out.append(f'\t(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) '
                   f'(layer "Edge.Cuts") (stroke (width 0.05) (type default)))')
    out.append(')')
    return '\n'.join(out) + '\n'


def _fanout(tmp, method):
    src = os.path.join(tmp, 'in.kicad_pcb')
    dst = os.path.join(tmp, f'out_{method}.kicad_pcb')
    with open(src, 'w') as fh:
        fh.write(_board_text())
    cmd = [PY, '-X', 'utf8', os.path.join(ROOT, 'py_router', 'bga_fanout.py'),
           src, '--output', dst, '--component', 'U1', '--layers', 'F.Cu', 'B.Cu',
           '--track-width', '0.2', '--clearance', '0.15', '--via-size', '0.3',
           '--via-drill', '0.15', '--escape-method', method, '--escalation', 'off',
           '--no-fix-drc-settings']
    res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=600)
    assert res.returncode == 0, res.stdout[-3000:] + res.stderr[-3000:]
    line = next(l for l in res.stdout.splitlines() if l.startswith('JSON_SUMMARY:'))
    return dst, json.loads(line.split(':', 1)[1]), res.stdout


def _own_ball_grazes(path):
    """pad-segment violations at 0.15 against U1's balls in the written board."""
    import io
    import contextlib
    from check_drc import run_drc
    with contextlib.redirect_stdout(io.StringIO()):
        viols = run_drc(path, clearance=0.15, quiet=True, max_print=0,
                        check_sizes=False)
    return [v for v in viols if v['type'] == 'pad-segment']


@pytest.mark.integration
def test_channel_engine_drops_runs_it_cannot_keep_clear_of_its_own_balls():
    with tempfile.TemporaryDirectory() as tmp:
        dst, summary, stdout = _fanout(tmp, 'channel')
        grazes = _own_ball_grazes(dst)
        assert grazes == [], (len(grazes), grazes[:3])
        assert summary['drc_grazes']['pad_segment'] == 0, summary['drc_grazes']
        # the inner balls have no legal channel at 0.2/0.15 on a 0.8 pitch:
        # they must be reported dropped, not shipped as escapes
        assert summary['failed'] > 0, summary
        assert 'SilkRoute #3024' in stdout
        # every ball is accounted for, and the clean escapes still ship
        # (before the fix: 21 escaped, 14 of their runs grazing a ball)
        assert summary['escaped'] + summary['failed'] == N * N, summary
        assert summary['escaped'] >= 12, summary


@pytest.mark.integration
def test_auto_escape_ships_no_own_ball_graze():
    # Guard, not the repro: on this board the under-pad rescue already won
    # before the fix. SilkRoute's fixture a (tests/test_krt_channel_own_ball_
    # clearance_3024.py there) is the board where the grazing channel won.
    with tempfile.TemporaryDirectory() as tmp:
        dst, summary, _ = _fanout(tmp, 'auto')
        grazes = _own_ball_grazes(dst)
        assert grazes == [], (len(grazes), grazes[:3])
        assert summary['drc_grazes']['pad_segment'] == 0, summary['drc_grazes']


def test_helper_drops_only_the_grazing_route_and_reports_the_ball():
    from kicad_parser import Pad
    from bga_fanout.types import FanoutRoute, create_track, route_uid
    from bga_fanout.own_ball_clearance import drop_routes_grazing_own_balls

    def pad(num, x, y, net):
        return Pad(component_ref='U1', pad_number=num, global_x=x, global_y=y,
                   local_x=x, local_y=y, size_x=BALL, size_y=BALL, shape='circle',
                   layers=['F.Cu', 'F.Paste', 'F.Mask'], net_id=net,
                   net_name=f'N{net}')

    balls = [pad('A1', 0.0, 0.0, 1), pad('A2', 0.8, 0.0, 2),
             pad('B1', 0.0, 0.8, 3), pad('B2', 0.8, 0.8, 4)]
    # route 1: runs along y=0.4 -- the channel between rows A and B, 0.05 mm
    # from the balls on both sides. route 2: leaves A2 straight up, clear.
    r1 = FanoutRoute(pad=balls[0], pad_pos=(0.0, 0.0), stub_end=(0.4, 0.4),
                     exit_pos=(-2.0, 0.4), layer='F.Cu')
    r2 = FanoutRoute(pad=balls[1], pad_pos=(0.8, 0.0), stub_end=(0.8, -2.0),
                     exit_pos=(0.8, -2.0), layer='F.Cu')
    tracks = [
        create_track((0.0, 0.0), (0.4, 0.4), 0.2, 'F.Cu', 1, route_uid=route_uid(r1)),
        create_track((0.4, 0.4), (1.6, 0.4), 0.2, 'F.Cu', 1, route_uid=route_uid(r1)),
        create_track((0.8, 0.0), (0.8, -2.0), 0.2, 'F.Cu', 2, route_uid=route_uid(r2)),
    ]
    vias = [{'x': 0.0, 'y': 0.0, 'net_id': 1, 'size': 0.3, 'drill': 0.15}]
    routes = [r1, r2]
    labels, lost = drop_routes_grazing_own_balls(
        routes, tracks, vias, balls, 0.15, ['F.Cu', 'B.Cu'], {1: 'N1', 2: 'N2'})
    assert routes == [r2]
    assert all(t['net_id'] == 2 for t in tracks) and len(tracks) == 1
    assert vias == []
    assert lost == ['N1']
    assert len(labels) == 1 and labels[0].startswith('N1 ball A1 (against ')

    # at a clearance the channel does fit, nothing is touched
    routes, tracks2 = [r1, r2], [dict(t) for t in tracks]
    labels, lost = drop_routes_grazing_own_balls(
        routes, tracks2, [], balls, 0.04, ['F.Cu', 'B.Cu'], {})
    assert labels == [] and lost == [] and len(routes) == 2


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
