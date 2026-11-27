"""SilkRoute #3016: the BGA escape must not depend on where the board sits.

The same TFBGA-216 board escaped 55 of 57 nets in place and 48 of 57 when
every footprint moved +0.2 mm in x. Two exact ties were being broken by the
last ULP of ABSOLUTE coordinates:

* the under-pad engine's ``_Occ`` lattice: a ball centre sits exactly on a
  lattice point (the window margin and the half-pitch are whole multiples of
  res = pitch/32), so ``int((x - x0) / res)`` landed it in cell k or k-1
  depending on the float noise of x and x0 -- and every disk / capsule raster
  around it moved with it;
* ``find_escape_channel``: a middle-column ball is exactly as far from the
  left edge as from the right, and every ball is exactly half-way between
  the channel above and the one below.

Each check below builds the same geometry at many absolute offsets and asserts
the lattice / the choice is identical in the array's own frame.

    pytest tests/test_3016_translation_invariant_lattice.py
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'py_router'))
sys.path.insert(0, os.path.join(ROOT, 'py_tools'))

from bga_fanout.underpad import _Occ  # noqa: E402
from bga_fanout.escape import find_escape_channel  # noqa: E402
from bga_fanout.grid import calculate_channels  # noqa: E402
from bga_fanout.types import BGAGrid  # noqa: E402

PITCH = 0.8
N = 15
RES = PITCH / 32.0
MARGIN = 1.5          # max(exit_margin + 0.5, 1.0) for exit_margin = 1.0
# The board positions #3016 measured, plus odd ones; every one is a
# translation of the same array.
ORIGINS = [165.01 + d for d in (-0.5, -0.3, -0.2, -0.1, 0.0, 0.1, 0.2, 0.3,
                                0.5, 0.8, 0.123, 1.7, -2.35)] + [0.0, 12.3456, 301.7]


def _grid(cx, cy):
    cols = [cx + (i - N // 2) * PITCH for i in range(N)]
    rows = [cy + (i - N // 2) * PITCH for i in range(N)]
    return BGAGrid(pitch_x=PITCH, pitch_y=PITCH, rows=rows, cols=cols,
                   center_x=(cols[0] + cols[-1]) / 2, center_y=(rows[0] + rows[-1]) / 2,
                   min_x=cols[0] - PITCH / 2, max_x=cols[-1] + PITCH / 2,
                   min_y=rows[0] - PITCH / 2, max_y=rows[-1] + PITCH / 2)


def _occ(g):
    return _Occ((g.min_x - MARGIN, g.min_y - MARGIN, g.max_x + MARGIN, g.max_y + MARGIN),
                RES, ['F.Cu', 'B.Cu'])


def _frame(cx, cy):
    g = _grid(cx, cy)
    occ = _occ(g)
    balls = [(x, y) for y in g.rows for x in g.cols]
    cells = [occ.cell(x, y) for x, y in balls]
    disks = [tuple(occ._disk_spans(x, y, 0.3)) for x, y in balls[::7]]
    caps = [tuple(occ._capsule_spans((x, y), (x + PITCH / 2, y + PITCH / 2), 0.225))
            for x, y in balls[::11]]
    return (occ.nx, occ.ny), cells, disks, caps


def test_ball_centres_land_on_their_lattice_point_wherever_the_board_sits():
    for ox in ORIGINS:
        g = _grid(ox, 83.51)
        occ = _occ(g)
        # ball i is MARGIN + PITCH/2 + i*PITCH from the window edge: an exact
        # lattice point, so it must be cell 76 + 32*i, never one less
        got = [occ.cell(x, g.rows[0])[0] for x in g.cols]
        assert got == [76 + 32 * i for i in range(N)], (ox, got)


def test_lattice_rasters_are_identical_under_translation():
    ref = _frame(165.01, 83.51)
    for ox in ORIGINS:
        for oy in (83.51, 83.81, 84.51, 7.0):
            assert _frame(ox, oy) == ref, (ox, oy)


def _choices(cx, cy):
    g = _grid(cx, cy)
    chans = calculate_channels(g)
    out = []
    for y in g.rows[1:-1]:
        for x in g.cols[1:-1]:
            ch, d = find_escape_channel(x, y, g, chans)
            out.append((d, ch.orientation, ch.index))
    return out


def test_escape_channel_choice_is_identical_under_translation():
    ref = _choices(165.01, 83.51)
    # the ties are real: the middle column has left == right, and every ball
    # is equidistant from two channels -- the stable order picks the first
    assert ref[(N - 2) * (N // 2 - 1) + (N // 2 - 1)][0] == 'left'
    for ox in ORIGINS:
        for oy in (83.51, 83.81, 84.51, 7.0):
            assert _choices(ox, oy) == ref, (ox, oy)


if __name__ == '__main__':
    import pytest
    sys.exit(pytest.main([__file__, '-q']))
