#!/usr/bin/env python3
"""Dogbone escape fanout for fine-pitch peripheral QFP/QFN pads (backlog #4).

On a 0.5 mm-pitch QFP the copper-free gap between adjacent pads is ~0.2 mm — a
0.2 mm track plus 2x0.2 mm clearance (0.6 mm) cannot fan out laterally between
pads on the surface layer, so the router cannot turn an escaped pad toward its
destination and the net fails (kit: 86/207). A radial escape *does* fit (parallel
stubs sit a full pitch apart), so the fix is a **dogbone**: a short radial escape
stub from each pad to a via that drops the net onto an inner layer, where it can
fan out freely. Inner layers are wide open at exactly these dense fields.

Adjacent dogbone vias at one pitch (0.5 mm) would collide, so via radial depth is
**staggered by along-edge parity** (two rows): same-row vias sit two pitches
apart, diagonal neighbours ~0.707 mm apart — both clear a 0.4 mm via at 0.2 mm.
Each dogbone is emitted only if it clears existing copper and the dogbones
already placed. The clearance gate mirrors ``check_drc`` exactly (issue #2):
pads are modelled as layer-aware rounded **rects** (not ``max(sx,sy)/2`` discs,
which falsely rejected vias beside a long power-pad edge), vias as through-hole
circles, with check_drc's own tolerance — so every via this accepts is
DRC-geometry-clean and a back-side pad never blocks a front-side stub. Pads on
unroutable single-pad / ``unconnected-*`` nets are skipped (escaping them only
drops an orphan stub). Pads that cannot fit a clean dogbone are left for the
router to attempt on the surface (no regression).

This runs BEFORE route.py: the router then routes each escaped net from its
inner-layer via instead of the blocked surface pad.

Usage:
    python qfp_dogbone_fanout.py in.kicad_pcb out.kicad_pcb
        [--components U102 U301] [--nets ...] [--exclude-nets GND +3.3V ...]
        [--inner-layer In1.Cu] [--via-size 0.4] [--via-drill 0.2]
        [--stub-width 0.15] [--clearance 0.2] [--stagger 0.5] [--retry] [-v]
"""

#: #937 registry: which door(s) show this tool, and whether it changes
#: the board. Read by krt_registry.py -- by AST, never imported.
KRT_TOOL = {'scope': ['routing'], 'kind': 'actor'}

import argparse
import math
import sys
import uuid as _uuidmod
from collections import defaultdict
from typing import Dict, List, Optional, Set, Tuple

import _path  # noqa: F401  (#1609 port: the engine modules live in ../py_router)

from kicad_parser import parse_kicad_pcb, KICAD_10_MIN_VERSION   # noqa: E402
from plane_pad_tap import pad_is_fine_pitch        # noqa: E402
from check_drc import point_to_rect_distance       # noqa: E402


def _resolve_inner_layer(pcb, requested: str, surface: str = 'F.Cu') -> str:
    """The dogbone via drops from the surface to an inner routing layer. If the
    requested layer isn't on THIS board — e.g. the ``In1.Cu`` default on a
    2-layer board — fall back to the first available non-surface copper layer
    (``B.Cu`` on a 2-layer board) so we never emit a via to a phantom layer that
    would corrupt the board. If the stackup is unknown (no parsed copper layers,
    e.g. a synthetic fixture) trust the caller's request unchanged."""
    copper = pcb.board_info.copper_layers if pcb.board_info else []
    if not copper or requested in copper:
        return requested
    for layer in copper:
        if layer != surface:
            return layer
    return requested


def _through_via_bottom(pcb, surface: str = 'F.Cu') -> str:
    """The bottom copper layer for a THROUGH-HOLE dogbone via (surface -> here).

    A dogbone via must span the full stack, not a blind ``surface -> In1`` slice.
    Both the routing obstacle map and ``check_drc`` already model *every* via as
    through-hole (block / conflict on all copper layers); connectivity was the
    lone subsystem honouring the literal emitted span. So a blind ``F.Cu-In1``
    via paired with a connecting trace the router laid on ``In2``/``B.Cu`` split
    the net into two disconnected components while ``route.py`` still counted it
    "routed" — issue #11. Spanning ``surface -> bottom copper`` makes the emitted
    via agree with how the rest of the toolchain already treats it, so the trace
    connects on whatever layer the router picks. (Until the router grows real
    blind/buried-via layer-pair state — issue #13 — through-hole is the only
    span the tools actually honour.)"""
    copper = pcb.board_info.copper_layers if pcb.board_info else []
    for layer in reversed(copper):
        if layer != surface:
            return layer
    return 'B.Cu'


_UUID_NS = _uuidmod.UUID('7d0f9e2a-3c4b-4a1d-8e6f-1a2b3c4d5e6f')

# Clearance tolerance fraction — must match check_drc.run_drc's clearance_margin
# default so the placement gate accepts exactly what check_drc calls clean.
_MARGIN = 0.05


def _uid(seed: str) -> str:
    return str(_uuidmod.uuid5(_UUID_NS, seed))


# --------------------------------------------------------------------------- #
# fine-pitch component + per-pad edge analysis
# --------------------------------------------------------------------------- #
def detect_fine_pitch_components(pcb, min_pads: int = 8) -> List[str]:
    """Refs of components with many fine-pitch SMD pads (peripheral QFP/QFN)."""
    out = []
    for ref, fp in pcb.footprints.items():
        smd = [p for p in fp.pads if p.drill == 0]
        if len(smd) < min_pads:
            continue
        if sum(1 for p in smd if pad_is_fine_pitch(p, pcb)) >= min_pads:
            out.append(ref)
    return out


def _pad_edge(pad, bbox, tol=0.4):
    """(side, (ux, uy)) — chip side the pad sits on and its outward escape unit
    vector. bbox is the pad-centre bounding box (min_x, min_y, max_x, max_y)."""
    min_x, min_y, max_x, max_y = bbox
    x, y = pad.global_x, pad.global_y
    d = {'top': abs(y - min_y), 'bottom': abs(y - max_y),
         'left': abs(x - min_x), 'right': abs(x - max_x)}
    side = min(d, key=d.get)
    if d[side] > tol:
        return None, (0.0, 0.0)        # interior / EP pad — no peripheral escape
    return side, {'top': (0.0, -1.0), 'bottom': (0.0, 1.0),
                  'left': (-1.0, 0.0), 'right': (1.0, 0.0)}[side]


def _pad_radial_half(pad, side) -> float:
    """Half the pad's radial (perpendicular-to-edge) extent."""
    return (pad.size_y if side in ('top', 'bottom') else pad.size_x) / 2.0


# --------------------------------------------------------------------------- #
# clearance gate (a dogbone must not collide with foreign copper / each other)
# --------------------------------------------------------------------------- #
def _on_layer(layers, drill, layer) -> bool:
    """Whether copper on the given layer is blocked by a pad/seg with these
    layers. Through-hole (drill>0) and the ``*.Cu`` wildcard hit every layer."""
    return drill > 0 or layer in layers or '*.Cu' in layers


def _pad_corner_radius(pad) -> float:
    """Corner radius of a pad's copper, mirroring check_drc's pad geometry:
    circle/oval -> a stadium (min half-dim); roundrect -> rratio * min dim;
    rect/other -> sharp corners."""
    if pad.shape in ('circle', 'oval'):
        return min(pad.size_x, pad.size_y) / 2.0
    if pad.shape == 'roundrect':
        return pad.roundrect_rratio * min(pad.size_x, pad.size_y)
    return 0.0


class _Obstacles:
    """Foreign-net (and same-net through-hole) copper for a clearance check
    around dogbone vias/stubs. Cheap grid bucket over pads (modelled as axis-
    aligned rects, mirroring ``check_drc``), via copper (circles), drill holes,
    and track bodies. Modelling a 0.3x1.6 mm power pad as a *rect* — not a
    ``max(sx, sy)/2`` = 0.8 mm disk — is what lets a laterally-adjacent signal
    via clear it; the disk model falsely rejected ~every via beside a long
    edge (backlog #2 / item A1)."""

    # rec layout (per-kind tuple): (kind, x, y, a, b, corner_r, drill_r, net, surf)
    #   pad: a, b = half_x, half_y          (rect, corner_r per shape)
    #   via: a    = copper_r, b unused      (circle: corner_r == a)
    #   surf      = blocks copper on the surface layer (for the F.Cu stub check;
    #               a via is through-hole so always True)

    def __init__(self, pcb, surface='F.Cu', cell=1.0):
        self.cell = cell
        self.surface = surface
        self.grid = defaultdict(list)
        self._max_half = 0.0   # largest pad half-extent, for the search reach
        for fp in pcb.footprints.values():
            for p in fp.pads:
                hx, hy = p.size_x / 2.0, p.size_y / 2.0
                self._max_half = max(self._max_half, hx, hy)
                surf = _on_layer(p.layers, p.drill, surface)
                self._add(('pad', p.global_x, p.global_y, hx, hy,
                           _pad_corner_radius(p), p.drill / 2.0, p.net_id, surf))
        for v in pcb.vias:
            vr = v.size / 2.0
            self._max_half = max(self._max_half, vr)
            self._add(('via', v.x, v.y, vr, 0.0, vr, v.drill / 2.0, v.net_id, True))
        # track bodies (segment-to-point distance, half-width radius), per layer
        self.segs = [(s.start_x, s.start_y, s.end_x, s.end_y, s.width / 2.0,
                      s.net_id, s.layer) for s in pcb.segments]

    def _add(self, rec):
        x, y = rec[1], rec[2]
        self.grid[(int(x / self.cell), int(y / self.cell))].append(rec)

    def _near(self, x, y, reach):
        cx, cy = int(x / self.cell), int(y / self.cell)
        span = int(reach / self.cell) + 1
        for dx in range(-span, span + 1):
            for dy in range(-span, span + 1):
                yield from self.grid.get((cx + dx, cy + dy), ())

    def via_ok(self, x, y, copper_r, drill_r, net_id, clearance, hole_clear,
               extra_vias, extra_stubs=()):
        """True if a via at (x,y) clears foreign copper, all drills, the
        already-placed dogbone vias in extra_vias, and their escape stubs in
        extra_stubs (each (x1,y1,x2,y2,half,net))."""
        # Mirror check_drc's tolerance exactly (accept iff dist >= required -
        # clearance*margin) so this gate is neither stricter than the DRC it
        # answers to — which would drop placements check_drc calls clean — nor
        # looser, which would emit violations.
        clr = clearance * (1.0 - _MARGIN)
        hclr = hole_clear * (1.0 - _MARGIN)
        # reach must cover the farthest obstacle that can still conflict: a pad
        # whose centre is copper_r + (its half-extent) + clearance away.
        reach = copper_r + self._max_half + clearance
        for rec in self._near(x, y, reach):
            kind, ox, oy, a, b, corner_r, odr, onet, _surf = rec
            if kind == 'pad':
                # pad-via clearance is different-net only (check_drc skips a pad
                # and its own net's via — they are meant to connect). A through-
                # hole via conflicts with copper on any layer, so no layer filter.
                if onet != net_id:
                    d = point_to_rect_distance(x, y, ox, oy, a, b, corner_r)
                    if d < copper_r + clr:              # edge-to-edge
                        return False
            else:  # via-via copper — same AND different net (check_drc VIA-VIA)
                d = math.hypot(x - ox, y - oy)
                if d < copper_r + a + clr:
                    return False
            if odr > 0:                                 # hole-to-hole, any net
                if math.hypot(x - ox, y - oy) < drill_r + odr + hclr:
                    return False
        for (vx, vy, vcr, vdr, vnet) in extra_vias:
            d = math.hypot(x - vx, y - vy)
            if d < copper_r + vcr + clr:
                return False
            if d < drill_r + vdr + hclr:
                return False
        # foreign track bodies (a through-hole via hits any copper layer)
        for (sx, sy, ex, ey, hw, snet, slayer) in self.segs:
            if snet == net_id or not slayer.endswith('.Cu'):
                continue
            if _pt_seg_dist(x, y, sx, sy, ex, ey) < copper_r + hw + clr:
                return False
        # already-emitted dogbone stubs
        for (sx, sy, ex, ey, shalf, snet) in extra_stubs:
            if snet == net_id:
                continue
            if _pt_seg_dist(x, y, sx, sy, ex, ey) < copper_r + shalf + clr:
                return False
        return True

    def stub_ok(self, x1, y1, x2, y2, width, net_id, clearance, extra_vias,
                extra_stubs=()):
        """True if an escape stub (pad centre -> via centre) clears foreign
        copper, the placed dogbone vias, and their stubs. On the nominal radial
        layout this always holds, so gating it keeps a clean board byte-
        identical while rejecting the dense-corner collisions a circle obstacle
        model used to wave through."""
        half = width / 2.0
        clr = clearance * (1.0 - _MARGIN)
        seglen = math.hypot(x2 - x1, y2 - y1)
        nsamp = max(8, int(seglen / 0.05))
        for i in range(nsamp + 1):
            t = i / nsamp
            px = x1 + t * (x2 - x1)
            py = y1 + t * (y2 - y1)
            reach = half + self._max_half + clearance
            for rec in self._near(px, py, reach):
                kind, ox, oy, a, b, corner_r, _odr, onet, surf = rec
                if onet == net_id:
                    continue
                if kind == 'pad':
                    # the stub is on the surface layer; a pad only blocks it if
                    # it has copper there (or is through-hole)
                    if surf and point_to_rect_distance(
                            px, py, ox, oy, a, b, corner_r) < half + clr:
                        return False
                elif math.hypot(px - ox, py - oy) < half + a + clr:  # via: all layers
                    return False
        for (vx, vy, vcr, _vdr, vnet) in extra_vias:
            if vnet == net_id:
                continue
            if _pt_seg_dist(vx, vy, x1, y1, x2, y2) < half + vcr + clr:
                return False
        # foreign track bodies — segment clearance is same-layer only (check_drc)
        for (sx, sy, ex, ey, hw, snet, slayer) in self.segs:
            if snet == net_id or slayer != self.surface:
                continue
            if _seg_seg_dist(x1, y1, x2, y2, sx, sy, ex, ey) < half + hw + clr:
                return False
        for (sx, sy, ex, ey, shalf, snet) in extra_stubs:
            if snet == net_id:
                continue
            if _seg_seg_dist(x1, y1, x2, y2, sx, sy, ex, ey) < half + shalf + clr:
                return False
        return True


def _pt_seg_dist(px, py, ax, ay, bx, by) -> float:
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    if L2 == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _seg_seg_dist(ax, ay, bx, by, cx, cy, dx, dy) -> float:
    """Minimum distance between two segments AB and CD."""
    # If they intersect, distance is 0.
    d1 = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)
    d2 = (bx - ax) * (dy - ay) - (by - ay) * (dx - ax)
    d3 = (dx - cx) * (ay - cy) - (dy - cy) * (ax - cx)
    d4 = (dx - cx) * (by - cy) - (dy - cy) * (bx - cx)
    if ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)):
        return 0.0
    return min(_pt_seg_dist(cx, cy, ax, ay, bx, by),
               _pt_seg_dist(dx, dy, ax, ay, bx, by),
               _pt_seg_dist(ax, ay, cx, cy, dx, dy),
               _pt_seg_dist(bx, by, cx, cy, dx, dy))


# --------------------------------------------------------------------------- #
# planning
# --------------------------------------------------------------------------- #
# Retry-before-skip search (backlog #2 / item A1): when a pad's nominal radial
# via collides, probe deeper rows and small angular nudges before giving up.
# Ordered so the first hit is the smallest deviation from the nominal escape.
_RETRY_EXTRA_ROWS = (0.0, 1.0, 2.0)      # additional radial depth (x stagger)
_RETRY_NUDGE_DEG = (6.0, 12.0, 18.0)     # angular nudge off the radial, both signs


_NOMINAL = [(0.0, 0.0)]


def _retry_candidates():
    """Ordered (extra_rows, nudge_deg) retry offsets, smallest deviation first.
    Excludes the nominal (0, 0) — that is tried first in its own pass."""
    out = []
    for extra in _RETRY_EXTRA_ROWS:
        if extra > 0.0:
            out.append((extra, 0.0))         # straight, deeper
        for deg in _RETRY_NUDGE_DEG:
            out.append((extra, deg))
            out.append((extra, -deg))
    return out


def plan_dogbones(pcb, components, nets, exclude_nets, inner_layer,
                  via_size, via_drill, stub_width, clearance, hole_clear,
                  stagger, surface='F.Cu', verbose=False, retry=False):
    """Return list of dict dogbones: {pad, net_id, side, stub_end, via_xy}.

    Pass 1 places every pad's nominal radial escape (the conservative rect-model
    fanout). With ``retry=True`` a second pass retries only the pads pass 1
    skipped, with deeper rows and angular nudges; splitting the passes keeps
    retries from displacing a nominal placed later in iteration order, so the
    result is strictly a superset of the nominal-only fanout (retries only ever
    *add* escapes). Retry recovers more geometry-bound pads but pushes the router
    into a denser field — on kit it lifts single-ended routing 185 -> 190 yet
    leaves a couple of sub-tolerance plane-fill clips for the post-route DRC
    repairs, so it is off by default (backlog #2 / item A1)."""
    obst = _Obstacles(pcb, surface)
    vr, dr = via_size / 2.0, via_drill / 2.0
    placed_vias: List[Tuple[float, float, float, float, int]] = []
    placed_stubs: List[Tuple[float, float, float, float, float, int]] = []
    plan = []

    # pads-per-net: a net with <2 pads (or net 0) has nothing to route, so
    # escaping it only drops an orphan-stub via the router never picks up. Skip
    # those — KiCad names them ``unconnected-(REF-PIN-PadN)`` (kit U301 alone has
    # 61). Fewer orphan stubs + less congestion in the dense field.
    net_pad_count: Dict[int, int] = defaultdict(int)
    for fp in pcb.footprints.values():
        for p in fp.pads:
            net_pad_count[p.net_id] += 1

    # build the per-pad work list (ref, side, udir, pad, parity)
    work = []
    for ref in components:
        fp = pcb.footprints.get(ref)
        if not fp:
            continue
        smd = [p for p in fp.pads if p.drill == 0 and surface in p.layers]
        if not smd:
            continue
        xs = [p.global_x for p in smd]
        ys = [p.global_y for p in smd]
        bbox = (min(xs), min(ys), max(xs), max(ys))

        # group by side, order along the edge for parity stagger
        by_side = defaultdict(list)
        for p in smd:
            side, udir = _pad_edge(p, bbox)
            if side is None:
                continue
            if p.net_id == 0 or net_pad_count[p.net_id] < 2:
                continue                                  # unroutable single-pad net
            if nets and p.net_name not in nets:
                continue
            if p.net_name in exclude_nets:
                continue
            by_side[(side, udir)].append(p)

        for (side, udir), pads in by_side.items():
            key = (lambda q: q.global_x) if side in ('top', 'bottom') else (lambda q: q.global_y)
            pads.sort(key=key)
            for i, p in enumerate(pads):
                work.append((ref, side, udir, p, i % 2))

    def attempt(item, candidates):
        """Try candidate offsets for one pad; commit + return True on the first
        that clears both via and stub, else False."""
        ref, side, udir, p, parity = item
        rhalf = _pad_radial_half(p, side)
        base = rhalf + clearance + via_size / 2.0
        px, py = p.global_x, p.global_y
        for extra, deg in candidates:
            depth = base + parity * stagger + extra * stagger
            ang = math.radians(deg)
            ca, sa = math.cos(ang), math.sin(ang)
            dirx = udir[0] * ca - udir[1] * sa
            diry = udir[0] * sa + udir[1] * ca
            vx = px + dirx * depth
            vy = py + diry * depth
            if not obst.via_ok(vx, vy, vr, dr, p.net_id, clearance,
                               hole_clear, placed_vias, placed_stubs):
                continue
            # The escape stub (pad centre -> via centre) must also clear foreign
            # copper. The original emitter never checked it; on a clean radial
            # layout it always holds, so the nominal pass stays byte-identical
            # there while rejecting the dense-corner stub collisions a circle
            # obstacle model used to wave through.
            if not obst.stub_ok(px, py, vx, vy, stub_width, p.net_id,
                                clearance, placed_vias, placed_stubs):
                continue
            placed_vias.append((vx, vy, vr, dr, p.net_id))
            placed_stubs.append((px, py, vx, vy, stub_width / 2.0, p.net_id))
            plan.append({
                'ref': ref, 'pad': p.pad_number, 'net_id': p.net_id,
                'net_name': p.net_name, 'side': side,
                'pad_xy': (px, py),
                'stub_start': (px + udir[0] * rhalf, py + udir[1] * rhalf),
                'via_xy': (vx, vy),
            })
            return True
        return False

    # pass 1: nominal radial escape for every pad
    skipped_work = [it for it in work if not attempt(it, _NOMINAL)]
    # pass 2: deeper / nudged retries for the pads pass 1 could not place
    retry_cands = _retry_candidates() if retry else []
    skipped = 0
    for it in skipped_work:
        if not (retry_cands and attempt(it, retry_cands)):
            skipped += 1
            if verbose:
                ref, _side, _udir, p, _par = it
                print(f"    skip {ref}.{p.pad_number} ({p.net_name}) — via collision")
    return plan, skipped


# --------------------------------------------------------------------------- #
# emission
# --------------------------------------------------------------------------- #
def _net_token(pcb, net_id) -> str:
    """Match the file's net form for new copper. KiCad-9 / numeric-table boards
    (interf/kit) use numeric ``(net N)``; KiCad-10 name-only boards dropped the
    numeric net table, so new copper must reference the net by name —
    ``(net "name")``. A bare ``(net N)`` on such a board is non-idiomatic and
    KiCad won't resolve it."""
    if pcb.kicad_version >= KICAD_10_MIN_VERSION:
        name = pcb.net_id_to_name.get(net_id, "")
        return f'(net "{name}")'
    return f"(net {net_id})"


def emit(pcb, in_text, plan, inner_layer, surface, via_size, via_drill,
         stub_width) -> str:
    """Append dogbone vias + escape stubs to the board text before the final )."""
    # The dogbone via is a THROUGH-HOLE via (surface -> bottom copper), not a
    # blind surface->inner slice: see _through_via_bottom (issue #11). inner_layer
    # is retained in the signature for call-site compatibility but no longer
    # constrains the via span.
    bottom_layer = _through_via_bottom(pcb, surface)
    blocks = []
    for i, d in enumerate(plan):
        nid = d['net_id']
        (px, py), (sx, sy), (vx, vy) = d['pad_xy'], d['stub_start'], d['via_xy']
        net = _net_token(pcb, nid)
        # escape stub: pad centre -> via centre, on the surface layer
        blocks.append(
            f'\t(segment (start {px:.6f} {py:.6f}) (end {vx:.6f} {vy:.6f}) '
            f'(width {stub_width}) (layer "{surface}") {net} '
            f'(uuid "{_uid(f"{d["ref"]}.{d["pad"]}:stub")}"))')
        # via: through-hole, surface -> bottom copper (issue #11)
        blocks.append(
            f'\t(via (at {vx:.6f} {vy:.6f}) (size {via_size}) (drill {via_drill}) '
            f'(layers "{surface}" "{bottom_layer}") {net} '
            f'(uuid "{_uid(f"{d["ref"]}.{d["pad"]}:via")}"))')
    insert = "\n" + "\n".join(blocks) + "\n"
    idx = in_text.rstrip().rfind(')')
    return in_text[:idx] + insert + in_text[idx:]


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('input')
    ap.add_argument('output')
    ap.add_argument('--components', nargs='*', default=None,
                    help='component refs to fan out (default: auto-detect fine-pitch)')
    ap.add_argument('--nets', nargs='*', default=None,
                    help='only escape pads on these nets (default: all signal)')
    ap.add_argument('--nets-file', default=None,
                    help='file with one net name per line to escape (e.g. the '
                         'failed-net list from a baseline route) — more surgical '
                         'than escaping every fine-pitch pad')
    ap.add_argument('--exclude-nets', nargs='*', default=['GND', '+3.3V', 'GNDA'],
                    help='never escape pads on these (plane/power) nets')
    ap.add_argument('--inner-layer', default='In1.Cu')
    ap.add_argument('--surface', default='F.Cu')
    ap.add_argument('--via-size', type=float, default=0.4)
    ap.add_argument('--via-drill', type=float, default=0.2)
    ap.add_argument('--stub-width', type=float, default=0.15)
    ap.add_argument('--clearance', type=float, default=0.2)
    ap.add_argument('--hole-to-hole-clearance', type=float, default=0.2)
    ap.add_argument('--stagger', type=float, default=0.5)
    ap.add_argument('--retry', action='store_true',
                    help='after the nominal radial escape, retry geometry-bound '
                         'skips with deeper rows + angular nudges. Recovers more '
                         'escapes (kit single-ended 185->190) but the denser field '
                         'can leave sub-tolerance plane clips for the DRC repairs; '
                         'off by default')
    ap.add_argument('--verbose', '-v', action='store_true')
    args = ap.parse_args()

    print(f"Loading {args.input}...")
    pcb = parse_kicad_pcb(args.input)
    components = args.components or detect_fine_pitch_components(pcb)
    print(f"Fine-pitch components: {components}")

    effective_inner = _resolve_inner_layer(pcb, args.inner_layer, args.surface)
    if effective_inner != args.inner_layer:
        print(f"  inner layer {args.inner_layer!r} not on this board "
              f"({pcb.board_info.copper_layers}); dropping to {effective_inner!r}")
    args.inner_layer = effective_inner

    nets = set(args.nets) if args.nets else None
    if args.nets_file:
        with open(args.nets_file) as f:
            file_nets = {ln.strip() for ln in f if ln.strip()}
        nets = (nets | file_nets) if nets else file_nets
    plan, skipped = plan_dogbones(
        pcb, components, nets, set(args.exclude_nets), args.inner_layer,
        args.via_size, args.via_drill, args.stub_width, args.clearance,
        args.hole_to_hole_clearance, args.stagger, args.surface, args.verbose,
        retry=args.retry)

    print(f"\nDogbone escape fanout:")
    print(f"  dogbones placed: {len(plan)}")
    print(f"  pads skipped (collision): {skipped}")
    by_ref = defaultdict(int)
    for d in plan:
        by_ref[d['ref']] += 1
    for ref, n in sorted(by_ref.items()):
        print(f"    {ref}: {n}")

    if not plan:
        print("\nNothing to fan out.")
        return

    with open(args.input) as f:
        text = f.read()
    text = emit(pcb, text, plan, args.inner_layer, args.surface,
                args.via_size, args.via_drill, args.stub_width)
    with open(args.output, 'w') as f:
        f.write(text)
    print(f"\nWrote {len(plan)} dogbones -> {args.output}")


if __name__ == '__main__':
    main()
