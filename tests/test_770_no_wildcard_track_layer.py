"""SilkRein #770: no track or via is ever written on a layer SET such as `*.Cu`.

The vialess surface rescue of the BGA fanout (`_surface_gap_escape`) used the
first `.Cu` entry of a ball's own layer list as the track layer. For a drilled
pad that entry is the wildcard `*.Cu`, so a QFN with a thermal-via array got
GND segments on `(layer "*.Cu")` and KiCad refused the board ("undefined layers
(*.Cu)"). `failed_nets` repeats the net name once per dropped ball, and the
walk restarted at the net's first pad for each repeat: one identical copy per
via. Two post-route sites read the layer the same way for undrilled pads.

Run: .venv/bin/python -m pytest tests/test_770_no_wildcard_track_layer.py
"""
import os
import re
import sys
from collections import Counter
from types import SimpleNamespace

import pytest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(TESTS_DIR)
sys.path.insert(0, os.path.join(ROOT_DIR, 'py_router'))
sys.path.insert(0, os.path.join(ROOT_DIR, 'rust_router'))

import net_rescue  # noqa: E402,F401  (import order: before bga_fanout)
from bga_fanout import _surface_gap_escape, generate_bga_fanout  # noqa: E402
from kicad_parser import Via, parse_kicad_pcb  # noqa: E402
from kicad_writer import (add_tracks_and_vias_to_pcb,  # noqa: E402
                          generate_segment_sexpr, generate_via_sexpr,
                          modify_segment_layers)
from net_queries import pad_track_layer  # noqa: E402
from pcb_modification import close_soft_joints  # noqa: E402

LAYERS = ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu']
SMD_F = '"F.Cu" "F.Mask"'
#: The thermal-via pad of the board the fault was seen on: a hole as wide as
#: the pad (no annular ring), on every copper layer.
TH_LAYERS = '"*.Cu" "*.Mask" "F.SilkS"'


def _pad(num, typ, shape, x, y, w, h, layers, net):
    drill = '(drill 0.3)' if typ == 'thru_hole' else ''
    return (f'\t\t(pad "{num}" {typ} {shape} (at {x} {y}) (size {w} {h}) {drill} '
            f'(layers {layers}) (net {net[0]} "{net[1]}") (uuid "p{num}{x}{y}"))\n')


def _board(path, pads, nets):
    layers = ''.join(f'\t\t({i} "{n}" {"user" if n == "Edge.Cuts" else "signal"})\n' for i, n in (
        (0, 'F.Cu'), (4, 'In1.Cu'), (6, 'In2.Cu'), (2, 'B.Cu'), (25, 'Edge.Cuts')))
    net_text = ''.join(f'\t(net {i} "{n}")\n' for i, n in [(0, '')] + nets)
    path.write_text(
        '(kicad_pcb\n\t(version 20241229)\n\t(generator "test")\n'
        f'\t(layers\n{layers}\t)\n{net_text}'
        '\t(gr_rect\n\t\t(start 0 0)\n\t\t(end 30 30)\n'
        '\t\t(layer "Edge.Cuts")\n\t\t(uuid "e1")\n\t)\n'
        '\t(footprint "test:U"\n\t\t(layer "F.Cu")\n\t\t(uuid "u2")\n\t\t(at 15 15)\n'
        '\t\t(property "Reference" "U2"\n\t\t\t(at 0 0)\n\t\t)\n'
        f'{pads}\t)\n)\n')
    return str(path)


def _qfn_with_thermal_vias(tmp_path, typ='thru_hole', layers=TH_LAYERS):
    """20-pin 0.5 mm QFN with a 5 x 3 array of GND pads named "PAD"."""
    gnd, pads, nets = (1, 'GND'), '', [(1, 'GND')]
    k = 0
    for side in range(4):
        for i in range(5):
            a = -1.0 + 0.5 * i
            x, y = [(a, -1.75), (1.75, a), (a, 1.75), (-1.75, a)][side]
            w, h = (0.25, 0.6) if side in (0, 2) else (0.6, 0.25)
            k += 1
            net = gnd if k in (1, 9) else (k + 1, f'S{k}')
            if net is not gnd:
                nets.append(net)
            pads += _pad(k, 'smd', 'rect', x, y, w, h, SMD_F, net)
    for r in range(3):
        for c in range(5):
            pads += _pad('PAD', typ, 'circle', (c - 2) * 0.5, (r - 1) * 0.5,
                         0.3, 0.3, layers, gnd)
    return _board(tmp_path / 'qfn.kicad_pcb', pads, nets)


def _array(tmp_path, layers=SMD_F, typ='smd'):
    """3 x 3 balls at 1 mm pitch, all on net A."""
    pads = ''.join(_pad(f'{r}{c}', typ, 'circle', c - 1.0, r - 1.0, 0.4, 0.4,
                        layers, (1, 'A')) for r in range(3) for c in range(3))
    pcb = parse_kicad_pcb(_board(tmp_path / 'array.kicad_pcb', pads, [(1, 'A')]))
    return pcb, pcb.footprints['U2']


def _copies(tracks):
    return Counter((frozenset((t['start'], t['end'])), t['layer']) for t in tracks)


# --- the reported fault, through the call net_rescue makes ------------------

@pytest.mark.parametrize('typ,layers', [('thru_hole', TH_LAYERS),
                                        ('smd', '"*.Cu" "*.Mask"')])
@pytest.mark.parametrize('track,clearance', [(0.3, 0.2), (0.1, 0.1)])
def test_fanout_of_a_thermal_via_array(tmp_path, typ, layers, track, clearance):
    src = _qfn_with_thermal_vias(tmp_path, typ, layers)
    pcb = parse_kicad_pcb(src)
    tracks, vias, _rm, _failed = generate_bga_fanout(
        pcb.footprints['U2'], pcb, net_filter=['GND'], layers=LAYERS,
        track_width=track, clearance=clearance, via_size=0.6, via_drill=0.3,
        escape_method='dogbone', plane_drop='off')
    assert {t['layer'] for t in tracks} <= set(LAYERS)
    assert max(_copies(tracks).values(), default=1) == 1

    out = str(tmp_path / 'out.kicad_pcb')
    assert add_tracks_and_vias_to_pcb(src, out, tracks, vias)
    with open(out, encoding='utf-8') as f:
        written = re.findall(r'\(segment.*?\(layer "([^"]+)"\)', f.read(), re.S)
    assert len(written) == len(tracks) and set(written) <= set(LAYERS)


# --- the rescue itself ------------------------------------------------------

def _rescue(pcb, fp, failed, tracks=(), vias=()):
    return _surface_gap_escape(fp, pcb, list(tracks), list(vias), failed,
                               0.15, 0.15, 0.5)


def test_rescue_never_walks_a_drilled_pad(tmp_path):
    pcb, fp = _array(tmp_path, TH_LAYERS, 'thru_hole')
    tracks, failed = _rescue(pcb, fp, ['A'] * 9)
    assert tracks == []
    assert failed == ['A'] * 9          # nothing laid, nothing claimed


@pytest.mark.parametrize('layers,want', [(SMD_F, 'F.Cu'),
                                         ('"B.Cu" "B.Mask"', 'B.Cu'),
                                         ('"*.Cu" "*.Mask"', 'F.Cu')])
def test_rescue_walks_an_smd_net_once_on_a_real_layer(tmp_path, layers, want):
    pcb, fp = _array(tmp_path, layers)
    tracks, failed = _rescue(pcb, fp, ['A'] * 9)
    assert failed == []
    assert len(tracks) == 2             # jog + corridor, not nine of each
    assert {t['layer'] for t in tracks} == {want}


def test_rescue_skips_a_ball_that_already_has_copper(tmp_path):
    """Escape-priority pass 2 runs with pass 1's copper on the board: the walk
    must start from another ball, not repeat pass 1's track."""
    from kicad_parser import Segment
    pcb, fp = _array(tmp_path)
    first, _ = _rescue(pcb, fp, ['A'])
    for t in first:
        pcb.segments.append(Segment(
            start_x=t['start'][0], start_y=t['start'][1],
            end_x=t['end'][0], end_y=t['end'][1],
            width=t['width'], layer=t['layer'], net_id=t['net_id']))
    second, _ = _rescue(pcb, fp, ['A'])
    assert second and second[0]['start'] != first[0]['start']
    # the same through the write list, as the rip-swap rescue passes it
    del pcb.segments[:]
    both, _ = _rescue(pcb, fp, ['A'], tracks=first)
    assert max(_copies(both).values()) == 1 and len(both) == 4


# --- the other two sites, and the helper ------------------------------------

@pytest.mark.parametrize('layers,want', [
    (['F.Cu', 'F.Mask'], 'F.Cu'), (['B.Cu'], 'B.Cu'), (['*.Cu', '*.Mask'], 'F.Cu'),
    (['F&B.Cu'], 'F.Cu'), (['*.Cu', 'B.Cu'], 'B.Cu'), (['F.Mask'], None), ([], None)])
def test_pad_track_layer(layers, want):
    assert pad_track_layer(SimpleNamespace(layers=layers), LAYERS) == want


def test_via_graze_bridge_uses_a_real_layer(tmp_path):
    """close_soft_joints ties a via parked beside an undrilled pad to it."""
    pcb, fp = _array(tmp_path, '"*.Cu" "*.Mask"')
    pad = fp.pads[0]
    pcb.vias.append(Via(x=pad.global_x - 0.52, y=pad.global_y, size=0.6, drill=0.3,
                        layers=['F.Cu', 'B.Cu'], net_id=pad.net_id))
    results = []
    close_soft_joints(results, pcb, None,
                      SimpleNamespace(clearance=0.15, track_width=0.15), 0.15)
    laid = [s for r in results for s in r['new_segments']]
    assert [s.layer for s in laid] == ['F.Cu']


# --- the writer -------------------------------------------------------------

@pytest.mark.parametrize('layer', ['*.Cu', 'F&B.Cu', '', None])
def test_writer_refuses_a_layer_set(layer):
    with pytest.raises(ValueError, match='not a single board layer'):
        generate_segment_sexpr((1, 2), (3, 4), 0.2, layer, 1, 'GND')
    with pytest.raises(ValueError, match='not a single board layer'):
        generate_via_sexpr(1, 2, 0.6, 0.3, ['F.Cu', layer], 1)


def test_layer_move_refuses_a_layer_set():
    text = generate_segment_sexpr((1, 2), (3, 4), 0.2, 'F.Cu', 1)
    mod = {'start': (1, 2), 'end': (3, 4), 'net_id': 1, 'old_layer': 'F.Cu'}
    moved, n = modify_segment_layers(text, [dict(mod, new_layer='B.Cu')])
    assert n == 1 and '(layer "B.Cu")' in moved
    with pytest.raises(ValueError, match='not a single board layer'):
        modify_segment_layers(text, [dict(mod, new_layer='*.Cu')])


def test_refused_write_leaves_no_board(tmp_path):
    src = _qfn_with_thermal_vias(tmp_path)
    out = tmp_path / 'refused.kicad_pcb'
    with pytest.raises(ValueError):
        add_tracks_and_vias_to_pcb(src, str(out), [
            {'start': (1, 1), 'end': (2, 2), 'width': 0.2, 'layer': '*.Cu',
             'net_id': 1}])
    assert not out.exists()


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
