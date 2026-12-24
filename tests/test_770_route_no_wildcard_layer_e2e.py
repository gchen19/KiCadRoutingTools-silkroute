"""SilkRein #770, end to end: route.py on a QFN with a ringless thermal-via array.

U2.9 is the only bare SMD GND pad. A foreign ring on F.Cu / In1.Cu / In2.Cu and
wide foreign strips under the pad rows leave it no via site, so the router and
the plain tap both fail and the net rescue's fanout rung runs. That rung used to
lay GND tracks on `(layer "*.Cu")` -- 32 of them on this board -- which KiCad
refuses to open.

Run: .venv/bin/python -m pytest tests/test_770_route_no_wildcard_layer_e2e.py
"""
import os
import re
import subprocess
import sys

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(TESTS_DIR)

LAYERS = ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu']


def _pad(num, typ, shape, x, y, w, h, layers, net):
    drill = '(drill 0.3)' if typ == 'thru_hole' else ''
    return (f'\t\t(pad "{num}" {typ} {shape} (at {x} {y}) (size {w} {h}) {drill} '
            f'(layers {layers}) (net {net[0]} "{net[1]}") (uuid "p{num}{x}{y}"))\n')


def _footprint(ref, x, y, pads):
    return (f'\t(footprint "test:{ref}"\n\t\t(layer "F.Cu")\n\t\t(uuid "{ref}")\n'
            f'\t\t(at {x} {y})\n\t\t(property "Reference" "{ref}"\n\t\t\t(at 0 0)\n'
            f'\t\t)\n{pads}\t)\n')


def _seg(x1, y1, x2, y2, w, layer, net):
    return (f'\t(segment\n\t\t(start {x1} {y1})\n\t\t(end {x2} {y2})\n\t\t(width {w})\n'
            f'\t\t(locked yes)\n\t\t(layer "{layer}")\n\t\t(net {net})\n'
            f'\t\t(uuid "s{x1}{y1}{x2}{y2}{layer}")\n\t)\n')


def _board_text():
    gnd, smd = (1, 'GND'), '"F.Cu" "F.Mask"'
    nets, qfn, k = [(0, ''), gnd], '', 0
    for side in range(4):
        for i in range(5):
            a = -1.0 + 0.5 * i
            x, y = [(a, -1.75), (1.75, a), (a, 1.75), (-1.75, a)][side]
            w, h = (0.25, 0.6) if side in (0, 2) else (0.6, 0.25)
            k += 1
            net = gnd if k == 9 else (k + 1, f'S{k}')
            if k != 9:
                nets.append(net)
            qfn += _pad(k, 'smd', 'rect', x, y, w, h, smd, net)
    for r in range(3):
        for c in range(5):
            qfn += _pad('PAD', 'thru_hole', 'circle', (c - 2) * 0.5, (r - 1) * 0.5,
                        0.3, 0.3, '"*.Cu" "*.Mask" "F.SilkS"', gnd)
    parts = _footprint('U2', 15, 15, qfn)
    for ref, at in (('TP1', 5), ('TP2', 25)):
        parts += _footprint(ref, at, at, _pad(1, 'smd', 'rect', 0, 0, 1, 1, smd, gnd))

    ring = [(12.4, 12.4), (17.6, 12.4), (17.6, 17.6), (12.4, 17.6)]
    foreign = ''.join(_seg(*ring[i], *ring[(i + 1) % 4], 0.2, layer, 3)
                      for i in range(4) for layer in LAYERS[:3])
    foreign += ''.join(_seg(12.6, y, 17.4, y, 0.6, 'In1.Cu', 3) for y in (12.7, 17.3))
    foreign += ''.join(_seg(*ends, 1.3, 'In2.Cu', 3) for ends in (
        (12.9, 16.95, 17.1, 16.95), (12.9, 13.05, 17.1, 13.05),
        (16.95, 13, 16.95, 17), (13.05, 13, 13.05, 17)))
    zone = ('\t(zone\n\t\t(net 1)\n\t\t(net_name "GND")\n\t\t(layer "B.Cu")\n'
            '\t\t(uuid "z1")\n\t\t(hatch edge 0.5)\n'
            '\t\t(connect_pads\n\t\t\t(clearance 0.2)\n\t\t)\n\t\t(min_thickness 0.2)\n'
            '\t\t(fill yes\n\t\t\t(thermal_gap 0.3)\n\t\t\t(thermal_bridge_width 0.3)\n'
            '\t\t)\n\t\t(polygon\n'
            '\t\t\t(pts (xy 1 1) (xy 29 1) (xy 29 29) (xy 1 29))\n\t\t)\n\t)\n')
    layers = ''.join(f'\t\t({i} "{n}" {"user" if n == "Edge.Cuts" else "signal"})\n' for i, n in (
        (0, 'F.Cu'), (4, 'In1.Cu'), (6, 'In2.Cu'), (2, 'B.Cu'), (25, 'Edge.Cuts')))
    return ('(kicad_pcb\n\t(version 20241229)\n\t(generator "test")\n'
            f'\t(layers\n{layers}\t)\n'
            + ''.join(f'\t(net {i} "{n}")\n' for i, n in nets)
            + '\t(gr_rect\n\t\t(start 0 0)\n\t\t(end 30 30)\n'
              '\t\t(layer "Edge.Cuts")\n\t\t(uuid "e1")\n\t)\n'
            + parts + zone + foreign + ')\n')


def test_net_rescue_writes_no_wildcard_layer(tmp_path):
    src, out = tmp_path / 'in.kicad_pcb', tmp_path / 'out.kicad_pcb'
    src.write_text(_board_text())
    r = subprocess.run(
        [sys.executable, os.path.join(ROOT_DIR, 'py_router', 'route.py'),
         str(src), str(out), '--nets', 'GND', '--layers', *LAYERS,
         '--track-width', '0.3', '--clearance', '0.2',
         '--via-size', '0.6', '--via-drill', '0.3'],
        capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    # The rung under test really ran: the fanout engine was asked for U2.
    assert re.search(r'Rescuing GND.*BGA Grid Analysis for U2', r.stdout, re.S), \
        r.stdout[-3000:]
    segs = re.findall(r'\(segment\s*\(start ([^)]*)\)\s*\(end ([^)]*)\).*?'
                      r'\(layer "([^"]+)"\)', out.read_text(), re.S)
    assert {s[2] for s in segs} <= set(LAYERS)
    assert len(segs) == len(set(segs)), 'identical copies of one track'


if __name__ == '__main__':
    import pytest
    sys.exit(pytest.main([__file__, '-q']))
