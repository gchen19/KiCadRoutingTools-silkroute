"""The single-net orphan-stub model the SilkRoute fork's prune_orphan_stubs.py
gates on (#1609 port).

Vendored from the fork's old `check_orphan_stubs.py` (0.18.2 line): SpatialIndex,
_endpoint_connected and find_net_orphans. Upstream v0.22 ships its own
py_tools/check_orphan_stubs.py WITHOUT find_net_orphans, so the prune tool
imports the model from here instead of editing the upstream file.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from typing import Dict, List, Optional, Set, Tuple

import _path  # noqa: F401  (the engine modules live in ../py_router)
from check_connected import point_in_polygon


_TOL = 0.02  # tolerant-coincidence / junction tolerance (mm), matches check_connected
ORPHAN_LAYERS = ['F.Cu', 'B.Cu', 'In1.Cu', 'In2.Cu']


class SpatialIndex:
    """Simple grid-based spatial index for fast proximity queries."""

    def __init__(self, points: Set[Tuple[float, float]], cell_size: float = 0.5):
        self.cell_size = cell_size
        self.grid: Dict[Tuple[int, int], List[Tuple[float, float]]] = defaultdict(list)
        for pt in points:
            cell = (int(pt[0] / cell_size), int(pt[1] / cell_size))
            self.grid[cell].append(pt)

    def has_nearby(self, pt: Tuple[float, float], tolerance: float = 0.15) -> bool:
        """Check if any point is within tolerance of pt."""
        cx, cy = int(pt[0] / self.cell_size), int(pt[1] / self.cell_size)
        # Check the cell and all 8 neighbors
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for p in self.grid.get((cx + dx, cy + dy), ()):
                    if abs(pt[0] - p[0]) < tolerance and abs(pt[1] - p[1]) < tolerance:
                        return True
        return False


def load_pcb_data(filename: str):
    """Load PCB data using kicad_parser."""
    from kicad_parser import parse_kicad_pcb
    return parse_kicad_pcb(filename)


def _endpoint_connected(pt: Tuple[float, float], segments: List[Dict],
                        vias: List[Tuple[float, float, float]] = None,
                        ph_pads: List[Tuple[float, float, float]] = None,
                        layer_pads: List[Tuple[float, float, float]] = None,
                        tol: float = 0.05) -> bool:
    """True if a degree-1 endpoint actually lands on same-net copper.

    The naive checker treated an endpoint as connected only if within a fixed
    0.15 mm of a via/pad CENTRE and only matched exact shared segment endpoints,
    so it mis-flagged copper that is electrically connected: a stub ending inside
    a via/pad's copper but >0.15 mm from its centre, a tap landing on another
    trace's body (T-junction), or two traces meeting near-coincidentally. This
    tests against the actual copper extents -- via radius, pad half-extent, trace
    half-width -- plus a small overlap margin, matching the connectivity model.

    vias / ph_pads span all layers; layer_pads are SMD pads on this layer. Each
    entry is (x, y, size) where size is the full diameter / max pad dimension.
    The endpoint's own segment is skipped (an endpoint trivially touches itself).
    """
    px, py = pt
    for group in (vias, ph_pads, layer_pads):
        for cx, cy, csize in (group or ()):
            if math.hypot(px - cx, py - cy) < csize / 2 + tol:
                return True
    for s in segments:
        sx, sy = s['start']
        ex, ey = s['end']
        if (px == sx and py == sy) or (px == ex and py == ey):
            continue  # the endpoint's own segment
        dx, dy = ex - sx, ey - sy
        seg_len_sq = dx * dx + dy * dy
        if seg_len_sq < 1e-12:
            continue
        # Nearest point on the whole segment (endpoints included): catches
        # T-junction taps, near-coincident endpoints, and collinear overlap.
        t = max(0.0, min(1.0, ((px - sx) * dx + (py - sy) * dy) / seg_len_sq))
        if math.hypot(px - (sx + t * dx), py - (sy + t * dy)) < s.get('width', 0.0) / 2 + tol:
            return True
    return False


def find_net_orphans(net_pads, net_vias, net_segments, net_zones,
                     layers: Optional[List[str]] = None
                     ) -> Dict[str, Set[Tuple[float, float]]]:
    """Orphan-stub positions for ONE net, from in-memory objects.

    Single source of truth shared by the file-level lint (find_orphan_stubs) and
    the prune gate (prune_orphan_stubs._net_orphan_count) — the "one model"
    principle, so the gate measures exactly what the lint reports.

    A degree-1 track endpoint is an orphan only if it connects to nothing. The
    legacy test (within 0.15mm of a via/pad CENTRE) over-counts badly: it is
    blind to (1) a track ending on a large pad's EXTENT, (2) a same-net zone
    pour, (3) a T-junction onto another track's body, and (4) near-but-not-bit-
    exact junctions. Each is a real connection, so we consult the same model
    check_connected uses. Returns {layer: set of (x, y)}.
    """
    from check_connected import point_on_segment, point_in_polygon  # noqa: E402

    if layers is None:
        layers = ORPHAN_LAYERS

    via_centres = {(v.x, v.y) for v in net_vias}
    through_hole = {(p.global_x, p.global_y) for p in net_pads
                    if p.drill > 0 or '*.Cu' in p.layers}
    segs_by_layer: Dict[str, List[Tuple]] = defaultdict(list)
    for s in net_segments:
        segs_by_layer[s.layer].append(
            (s.start_x, s.start_y, s.end_x, s.end_y, s.width))

    results: Dict[str, Set[Tuple[float, float]]] = {}
    for lyr in layers:
        segments = segs_by_layer.get(lyr, [])
        if not segments:
            continue

        endpoints = Counter()
        for sx, sy, ex, ey, _w in segments:
            endpoints[(sx, sy)] += 1
            endpoints[(ex, ey)] += 1
        single_endpoints = [pt for pt, count in endpoints.items() if count == 1]
        if not single_endpoints:
            continue

        # (a) centre-tolerance anchors (vias + through-hole pad centres), 0.15mm
        center_anchors = via_centres | through_hole
        center_idx = SpatialIndex(center_anchors) if center_anchors else None

        # (b) pad EXTENT disks on this layer (radius = half-diagonal) — a track
        # may legitimately terminate anywhere on a pad, not just its centre.
        pad_extents = []
        for pad in net_pads:
            if lyr in pad.layers or '*.Cu' in pad.layers:
                r = max(math.hypot(pad.size_x, pad.size_y) / 2.0, 0.15)
                pad_extents.append((pad.global_x, pad.global_y, r))

        zlist = [z for z in net_zones if z.layer == lyr]

        orphans = set()
        for pt in single_endpoints:
            x, y = pt
            # (a) near a via / through-hole pad centre
            if center_idx is not None and center_idx.has_nearby(pt):
                continue
            # (b) on a pad's extent (large-pad edge connection)
            if any((x - px) ** 2 + (y - py) ** 2 <= r * r
                   for px, py, r in pad_extents):
                continue
            # (c) inside a same-net zone pour on this layer
            if any(point_in_polygon(x, y, z.polygon) for z in zlist):
                continue
            # (d) tolerant coincidence with another endpoint (real junction
            #     written at near-but-not-bit-exact coords)
            if sum(c for (ex, ey), c in endpoints.items()
                   if abs(ex - x) < _TOL and abs(ey - y) < _TOL) >= 2:
                continue
            # (e) T-junction: lies on another track's body on this layer
            tj = False
            for sx, sy, ex, ey, w in segments:
                if (abs(x - sx) < _TOL and abs(y - sy) < _TOL) or \
                   (abs(x - ex) < _TOL and abs(y - ey) < _TOL):
                    continue  # this is the endpoint's own segment
                if point_on_segment(x, y, sx, sy, ex, ey, max(w / 2.0, _TOL)):
                    tj = True
                    break
            if tj:
                continue
            orphans.add(pt)

        if orphans:
            results[lyr] = orphans

    return results
