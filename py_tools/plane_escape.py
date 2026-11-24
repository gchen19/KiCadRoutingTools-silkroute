#!/usr/bin/env python3
"""Fine-pitch PLANE-PAD escape: stitch stranded fine-pitch pads to their plane.

This is the follow-on to `stitch_planes.py`.  After `route_planes.create_plane`
has via-stitched every reachable pad to its existing pour, a residue of pads is
left stranded -- typically the fine-pitch perimeter pads of QFP/QFN parts (e.g.
U102 LQFP-100, 0.5mm pitch) whose plane lives on a different copper layer.  A
plain stitch via (0.45mm) won't fit on the ~0.3mm pad nor in the ~0.2mm inter-pad
gap, and `create_plane`'s spiral search + fine-pitch retry can't find a clean spot
in the dense package, so those pads read as separate islands forever.

The real mechanism (measured on kit_n3): these pads strand because the THROUGH-via
passes through a congested signal layer (B.Cu) right at the pad, while the pad's
OWN layer (F.Cu) is open.  So `plane_escape` recovers them with a fab-fine "plane
drop" via -- the board's fine via floor (e.g. 0.3/0.15mm on 4 layers), small
enough to fit where the 0.45mm signal via cannot -- via two strategies, cheapest
first:
  1. via-in-pad: scan the pad's long axis for a point where the small through-via
     clears every foreign layer (the pad's B.Cu trace usually crosses at one spot,
     leaving the rest of the 1.6mm pad open).  No stub.
  2. else: drop the via at the nearest clean through-via spot and A*-route a stub
     to it on the pad's own (open) layer, reusing the engine's `route_via_to_pad`.
The via lands inside the net's existing pour outline on a plane layer, so
connectivity (which is fill-aware via point-in-polygon) joins it to the plane.

Why a standalone geometric post-pass (vs. reusing create_plane's obstacle map):
the via obstacle map does NOT rasterise foreign pour fills, and -- symmetrically
-- neither `check_drc` nor `check_connected` model pour copper for clearance (a
via inside a foreign pour outline is not a DRC error in this grader; the real
board carves an anti-pad at fill time).  So the only DRC the escape must satisfy
is via/stub clearance to other-net PADS / SEGMENTS / VIAS plus hole-to-hole.  We
validate every candidate with `check_drc`'s OWN primitive functions, called at
ZERO tolerance (PLACE_MARGIN, SilkRoute #2313), so an accepted placement is one the
grader accepts with its 5 % slack to spare -- and one KiCad's exact DRC accepts.

Two entry points, mirroring stitch_planes / negotiated_route:
  - `escape_planes_to_file(in, out, ...)`  -- file-based; route.py --stitch-planes + bench.
  - `escape_planes_inplace(pcb_data, ...)` -- in-memory; returns new vias/segs for the GUI.

A board with no pours, or no stranded fine-pitch plane pads, is a clean no-op
(returns empty), so wiring this into the pipeline stays regression-safe.
"""

#: #937 registry: which door(s) show this tool, and whether it changes
#: the board. Read by krt_registry.py -- by AST, never imported.
KRT_TOOL = {'scope': ['routing', 'combined'], 'kind': 'actor'}

import argparse
import json
import math
import shutil
import sys
import _path  # noqa: F401  (#1609 port: the engine modules live in ../py_router)
import time
from typing import Dict, List, Optional, Tuple

from kicad_parser import parse_kicad_pcb, Via, Segment, Pad
from check_connected import check_net_connectivity, point_in_polygon
import check_drc as drc

# --- Tunables (kept explicit so the escape geometry is easy to iterate on) -----
GRID = 0.1                # routing grid + via-candidate snap (mm); matches engine
SEARCH_MAX = 3.5          # search clean via spots up to this far from the pad (mm)
SEARCH_MIN = 0.5          # ...and at least this far (clear the pad's own copper)
OUTWARD_DOT = -1.0        # via-spot direction filter (-1 = any direction)
MAX_CANDIDATES = 16       # try at most this many clean via spots (nearest first)
NEIGHBOR_RADIUS = 3.0     # only DRC-check board features within this of a candidate
# SilkRoute #2313: PLACEMENT is strict. check_drc's primitives default to a 5 %
# GRADING tolerance (clearance_margin=0.05 -> 0.01 mm at a 0.2 mm rule), which is
# right for scoring a finished board but wrong for deciding where copper may go:
# KiCad's DRC has no such slack. Accepting at the grader's tolerance put a 0.6 mm
# escape via 0.1948 mm from a QFP pad on kit-dev-coldfire (rule 0.2) -- clean to
# check_drc, a clearance error to KiCad. 0 here is floored at FP_EPS_MM.
PLACE_MARGIN = 0.0
# Insight (kit_n3): fine-pitch QFP pads strand because the THROUGH-via passes
# through a congested signal layer (B.Cu) right at the pad, while the pad's own
# layer (F.Cu) is open.  So the escape drops the via a short way OUT, where every
# copper layer is clear, and threads a stub to it on the (open) pad layer.
# -------------------------------------------------------------------------------


def _snap(v: float) -> float:
    return round(v / GRID) * GRID


def detect_plane_nets(pcb_data) -> Dict[str, List]:
    """net_name -> [Zone, ...] for every net that owns a copper pour."""
    out: Dict[str, List] = {}
    for z in pcb_data.zones:
        if not z.net_name or not z.layer.endswith('.Cu'):
            continue
        out.setdefault(z.net_name, []).append(z)
    return out


def _all_board_pads(pcb_data) -> List[Pad]:
    pads = []
    for fp in pcb_data.footprints.values():
        pads.extend(fp.pads)
    return pads


def _pad_outward(pad: Pad, fp) -> Tuple[Tuple[float, float], float, Tuple[float, float]]:
    """Outward unit vector (along the pad's long axis, away from the footprint
    centre), the pad's long half-length, and the lateral unit vector.

    QFP/QFN perimeter pads are long+thin and point radially; the escape runs out
    along that long axis where the pad row has ended and there's open copper.
    """
    cx, cy = fp.x, fp.y
    px, py = pad.global_x, pad.global_y
    sx, sy = pad.size_x, pad.size_y
    if sy >= sx:
        # long axis is Y
        oy = 1.0 if (py - cy) >= 0 else -1.0
        return (0.0, oy), sy / 2.0, (1.0, 0.0)
    else:
        ox = 1.0 if (px - cx) >= 0 else -1.0
        return (ox, 0.0), sx / 2.0, (0.0, 1.0)


def _stranded_plane_pads(pcb_data, net_name, zones) -> List[Pad]:
    """Pads of `net_name` not connected to its pour, that need a via to reach a
    plane layer (SMD pad whose own layer carries no pour for this net)."""
    net = None
    for n in pcb_data.nets.values():
        if n.name == net_name:
            net = n
            break
    if net is None:
        return []
    zone_layers = {z.layer for z in zones}
    segs = [s for s in pcb_data.segments if s.net_id == net.net_id]
    vias = [v for v in pcb_data.vias if v.net_id == net.net_id]
    res = check_net_connectivity(net.net_id, segs, vias, net.pads, zones=zones)
    if res['num_components'] <= 1:
        return []
    # disconnected_pads entries: (x, y, layer, component_ref, ...)
    stranded_keys = {(round(loc[0], 3), round(loc[1], 3), loc[3])
                     for loc in res['disconnected_pads']}
    out = []
    for pad in net.pads:
        key = (round(pad.global_x, 3), round(pad.global_y, 3), pad.component_ref)
        if key not in stranded_keys:
            continue
        if pad.drill and pad.drill > 0:
            continue  # through-hole already spans every layer
        pad_layers = [l for l in pad.layers if l.endswith('.Cu') and '*' not in l]
        if any(l in zone_layers for l in pad_layers):
            continue  # pad already sits on a plane layer for this net
        out.append(pad)
    return out


def _via_clean(cand: Via, clearance: float, h2h: float, routing_layers,
               other_pads, all_vias, all_segments) -> bool:
    """True iff `cand` (a candidate stitch via) introduces no check_drc violation.

    Uses check_drc's own primitives at zero tolerance (PLACE_MARGIN, #2313):
    pad-via / via-segment copper for DIFFERENT nets, via-via copper for ALL nets
    (same-net overlap is the 'via-via-same-net' violation), hole-to-hole for all
    via drills and TH-pad drills.
    """
    vx, vy = cand.x, cand.y
    for pad in other_pads:
        if abs(pad.global_x - vx) > NEIGHBOR_RADIUS or abs(pad.global_y - vy) > NEIGHBOR_RADIUS:
            continue
        if pad.net_id != cand.net_id:
            viol, _ = drc.check_pad_via_overlap(pad, cand, clearance, routing_layers,
                                                 clearance_margin=PLACE_MARGIN)
            if viol:
                return False
        if pad.drill and pad.drill > 0:
            viol, _ = drc.check_pad_drill_via_overlap(pad, cand, h2h,
                                                       clearance_margin=PLACE_MARGIN)
            if viol:
                return False
    for v in all_vias:
        if abs(v.x - vx) > NEIGHBOR_RADIUS or abs(v.y - vy) > NEIGHBOR_RADIUS:
            continue
        viol, _ = drc.check_via_via_overlap(v, cand, clearance,
                                           clearance_margin=PLACE_MARGIN)
        if viol:
            return False
        viol, _ = drc.check_via_drill_overlap(v, cand, h2h,
                                             clearance_margin=PLACE_MARGIN)
        if viol:
            return False
    for seg in all_segments:
        if seg.net_id == cand.net_id:
            continue
        # Bounding-box prefilter on the WHOLE segment (a long diagonal can pass
        # near the via while both endpoints sit far away -- an endpoint test
        # would wrongly skip it).
        if (vx < min(seg.start_x, seg.end_x) - NEIGHBOR_RADIUS or
                vx > max(seg.start_x, seg.end_x) + NEIGHBOR_RADIUS or
                vy < min(seg.start_y, seg.end_y) - NEIGHBOR_RADIUS or
                vy > max(seg.start_y, seg.end_y) + NEIGHBOR_RADIUS):
            continue
        viol, _ = drc.check_via_segment_overlap(cand, seg, clearance,
                                               clearance_margin=PLACE_MARGIN)
        if viol:
            return False
    return True


def _stub_clean(stub: Segment, clearance: float, routing_layers,
                other_pads, all_vias, all_segments) -> bool:
    """True iff the pad->via stub introduces no check_drc violation (vs different
    -net pads/segments on its layer, and vs vias)."""
    # Stub bounding box, expanded by the check radius.
    bx0 = min(stub.start_x, stub.end_x) - NEIGHBOR_RADIUS
    bx1 = max(stub.start_x, stub.end_x) + NEIGHBOR_RADIUS
    by0 = min(stub.start_y, stub.end_y) - NEIGHBOR_RADIUS
    by1 = max(stub.start_y, stub.end_y) + NEIGHBOR_RADIUS
    for pad in other_pads:
        if pad.net_id == stub.net_id:
            continue
        if not (bx0 <= pad.global_x <= bx1 and by0 <= pad.global_y <= by1):
            continue
        viol, _, _ = drc.check_pad_segment_overlap(
            pad, stub, clearance, routing_layers, clearance_margin=PLACE_MARGIN)
        if viol:
            return False
    for v in all_vias:
        if v.net_id == stub.net_id:
            continue
        if not (bx0 <= v.x <= bx1 and by0 <= v.y <= by1):
            continue
        viol, _ = drc.check_via_segment_overlap(v, stub, clearance,
                                               clearance_margin=PLACE_MARGIN)
        if viol:
            return False
    for seg in all_segments:
        if seg.net_id == stub.net_id or seg.layer != stub.layer:
            continue
        if (max(seg.start_x, seg.end_x) < bx0 or min(seg.start_x, seg.end_x) > bx1 or
                max(seg.start_y, seg.end_y) < by0 or min(seg.start_y, seg.end_y) > by1):
            continue
        viol = drc.check_segment_overlap(seg, stub, clearance,
                                         clearance_margin=PLACE_MARGIN)[0]
        if viol:
            return False
        crossed, _ = drc.segments_cross(seg, stub)
        if crossed:
            return False
    return True


def _in_pour(x: float, y: float, zones) -> bool:
    return any(point_in_polygon(x, y, z.polygon) for z in zones)


def _via_in_pad_spot(pad, fp, zones, net_id, via_size, via_drill, clearance,
                     h2h, routing_layers, other_pads, vias, segments):
    """A clean through-via position INSIDE the pad copper, or None.

    The cheapest fine-pitch escape: a fab-fine 'plane drop' via (0.3mm) fits
    inside a 0.3mm QFP pad where the 0.45mm signal via cannot, so no stub is
    needed at all.  We scan along the pad's long axis (the part of the pad with
    room) for a point where the through-via clears every foreign layer -- the
    pad's own B.Cu signal trace usually only crosses the pad at one spot, leaving
    the rest of the 1.6mm pad open for the drop.
    """
    (ox, oy), long_half, _ = _pad_outward(pad, fp)
    px, py = pad.global_x, pad.global_y
    reach = max(0.0, long_half - via_size / 2.0)
    n = max(1, int(2 * reach / GRID))
    # Walk outer-tip -> inner-tip; prefer the outer half (clears the package body).
    for i in range(n + 1):
        t = reach - i * (2 * reach / n if n else 0.0)
        vx = _snap(px + ox * t)
        vy = _snap(py + oy * t)
        if not _in_pour(vx, vy, zones):
            continue
        cand = Via(x=vx, y=vy, size=via_size, drill=via_drill,
                   layers=['F.Cu', 'B.Cu'], net_id=net_id)
        if _via_clean(cand, clearance, h2h, routing_layers, other_pads,
                      vias, segments):
            return (vx, vy)
    return None


def _candidate_via_spots(pad, fp, zones, net_id, via_size, via_drill, clearance,
                         h2h, routing_layers, other_pads, vias, segments):
    """Clean, in-pour through-via spots near the pad, nearest first (capped).
    These are the targets the stub will be A*-routed to.  `OUTWARD_DOT` can bias
    the search to the pad's outward hemisphere; default -1 = any direction (under
    an LQFP the inward, under-package area is often the open one)."""
    (ox, oy), long_half, _ = _pad_outward(pad, fp)
    px, py = pad.global_x, pad.global_y
    spots = []
    seen = set()
    r = SEARCH_MIN
    while r <= SEARCH_MAX:
        steps = max(8, int(2 * math.pi * r / GRID))
        for k in range(steps):
            a = 2 * math.pi * k / steps
            dx, dy = math.cos(a), math.sin(a)
            if dx * ox + dy * oy < OUTWARD_DOT:
                continue  # behind the package / along the row -> skip
            vx = _snap(px + r * dx)
            vy = _snap(py + r * dy)
            key = (vx, vy)
            if key in seen:
                continue
            seen.add(key)
            if not _in_pour(vx, vy, zones):
                continue
            cand = Via(x=vx, y=vy, size=via_size, drill=via_drill,
                       layers=['F.Cu', 'B.Cu'], net_id=net_id)
            if _via_clean(cand, clearance, h2h, routing_layers, other_pads,
                          vias, segments):
                d = (vx - px) ** 2 + (vy - py) ** 2
                spots.append((d, vx, vy))
        r += GRID
    spots.sort(key=lambda s: s[0])
    return [(vx, vy) for _, vx, vy in spots[:MAX_CANDIDATES * 4]]


def board_via_floor(pcb_path) -> Dict[str, float]:
    """The board's OWN DRC minimums for a through via (SilkRoute #1913), from the
    sibling .kicad_pro's ``design_settings.rules``: ``drill`` (min through-hole),
    ``size`` (min via diameter, and min drill + 2 x min annular ring). Keys are
    absent when the board declares nothing (no project / rule unset)."""
    if not pcb_path:
        return {}
    try:
        from list_nets import board_constraint, read_design_rules
        dr = read_design_rules(pcb_path)
    except Exception:                                      # noqa: BLE001
        return {}
    drill = board_constraint(pcb_path, 'min_through_hole_diameter', dr) or 0.0
    size = board_constraint(pcb_path, 'min_via_diameter', dr) or 0.0
    ring = board_constraint(pcb_path, 'min_via_annular_width', dr) or 0.0
    out = {}
    if drill > 0:
        out['drill'] = round(drill, 4)
    if size > 0 or ring > 0:
        out['size'] = round(max(size, drill + 2.0 * ring), 4)
    return out


def raise_to_board_floor(size: float, drill: float, floor: Dict[str, float]
                         ) -> Tuple[float, float]:
    """``(size, drill)`` raised to ``board_via_floor``'s minimums, the ring kept
    at least as wide as the request's own (a raised drill grows the pad)."""
    ring = max(0.0, (size - drill) / 2.0)
    drill = max(drill, floor.get('drill', 0.0))
    size = max(size, floor.get('size', 0.0), drill + 2.0 * ring)
    return round(size, 4), round(drill, 4)


def plane_via_for_board(copper_layer_count: int, pcb_path=None,
                        floor: Optional[Dict[str, float]] = None
                        ) -> Tuple[float, float]:
    """Default fine-pitch escape ('plane drop') via: the fab fine-via floor for
    the layer count, raised to the board's own via minimums (SilkRoute #1913 --
    the bare fab floor, 0.25/0.15, failed DRC on any board declaring a larger
    min drill / via / ring). The fab floor alone when the board declares none."""
    from fab_tiers import fab_floor_min  # #1609 port: moved from list_nets
    fab = fab_floor_min(copper_layer_count)
    if floor is None:
        floor = board_via_floor(pcb_path)
    return raise_to_board_floor(fab['via_diameter'], fab['via_drill'], floor)


def escape_planes_inplace(pcb_data, *, track_width: float, clearance: float,
                          via_size: float, via_drill: float,
                          hole_to_hole_clearance: float = 0.25,
                          plane_via_size: Optional[float] = None,
                          plane_via_drill: Optional[float] = None,
                          board_path: Optional[str] = None,
                          grid_step: float = GRID, verbose: bool = False):
    """Escape stranded fine-pitch plane pads on an in-memory board (GUI path).

    Two strategies, cheapest first, with a fab-fine 'plane drop' via (default =
    the board's fine via floor, e.g. 0.3/0.15 on 4 layers) that fits where the
    0.45mm signal via cannot:
      1. via-in-pad -- a clean through-via INSIDE the pad copper (no stub).
      2. else, a via at the nearest clean through-via spot, with the stub
         A*-routed to it on the pad's own (open) layer via `route_via_to_pad`.
    Mutates pcb_data (appends the new Via/Segment objects -- the GUI identity-
    delta contract) and returns the new vias/segments as dicts.  No-op -> empty
    when no pours / nothing stranded.
    """
    plane_nets = detect_plane_nets(pcb_data)
    empty = {'escaped_pads': 0, 'attempted_pads': 0, 'vias': 0, 'plane_nets': []}
    if not plane_nets:
        return [], [], empty

    # Lazy engine imports (pull scipy/shapely via startup_checks).
    from routing_config import GridRouteConfig
    from plane_obstacle_builder import build_routing_obstacle_map
    from route_planes import route_via_to_pad

    routing_layers = [l for l in pcb_data.board_info.copper_layers if l.endswith('.Cu')]
    # Fine 'plane drop' via: small enough to fit in a fine-pitch pad. Default to
    # the fab fine via floor for the board's layer count (manufacturable; the
    # bench grades clearance, not via size).
    if plane_via_size is None or plane_via_drill is None:
        # Upstream (#439-era) split list_nets: fab_floors() is the nominal floor;
        # the deepest reachable fine-pitch escape via now comes from
        # fab_floor_min() (== the old fab_floors()['fine_via_*']), raised to the
        # board's own min via / drill / ring (SilkRoute #1913).
        dflt_size, dflt_drill = plane_via_for_board(
            len(routing_layers), board_path or getattr(pcb_data, 'source_path', None) or None)
        plane_via_size = plane_via_size or dflt_size
        plane_via_drill = plane_via_drill or dflt_drill
    other_pads = _all_board_pads(pcb_data)
    config = GridRouteConfig(
        track_width=track_width, clearance=clearance, via_size=plane_via_size,
        via_drill=plane_via_drill, grid_step=grid_step,
        hole_to_hole_clearance=hole_to_hole_clearance, layers=routing_layers)

    new_vias: List[Dict] = []
    new_segs: List[Dict] = []
    attempted = 0
    escaped = 0
    touched_nets = set()
    # Cache per-(net,layer) routing obstacle maps; invalidate the layer after a
    # placement so later stubs avoid the new copper.
    routing_obs_cache: Dict[Tuple[int, str], object] = {}

    def get_routing_obs(net_id, layer):
        key = (net_id, layer)
        if key not in routing_obs_cache:
            routing_obs_cache[key] = build_routing_obstacle_map(
                pcb_data, config, net_id, layer)
        return routing_obs_cache[key]

    for net_name, zones in plane_nets.items():
        net = next((n for n in pcb_data.nets.values() if n.name == net_name), None)
        if net is None:
            continue
        stranded = _stranded_plane_pads(pcb_data, net_name, zones)
        if not stranded:
            continue
        for pad in stranded:
            fp = pcb_data.footprints.get(pad.component_ref)
            if fp is None:
                continue
            attempted += 1
            pad_layer = next((l for l in pad.layers
                              if l.endswith('.Cu') and '*' not in l), 'F.Cu')
            placed = False

            # Strategy 1: via-in-pad (no stub).
            vip = _via_in_pad_spot(
                pad, fp, zones, net.net_id, plane_via_size, plane_via_drill,
                clearance, hole_to_hole_clearance, routing_layers, other_pads,
                pcb_data.vias, pcb_data.segments)
            if vip is not None:
                vx, vy = vip
                cand = Via(x=vx, y=vy, size=plane_via_size, drill=plane_via_drill,
                           layers=['F.Cu', 'B.Cu'], net_id=net.net_id)
                pcb_data.vias.append(cand)
                new_vias.append({'x': vx, 'y': vy, 'size': plane_via_size,
                                 'drill': plane_via_drill, 'layers': ['F.Cu', 'B.Cu'],
                                 'net_id': net.net_id})
                escaped += 1
                touched_nets.add(net_name)
                if verbose:
                    print(f"  escaped {pad.component_ref}.{pad.pad_number} {net_name} "
                          f"-> via-in-pad ({vx:.2f},{vy:.2f})")
                continue

            # Strategy 2: nearest clean spot + A*-routed stub.
            spots = _candidate_via_spots(
                pad, fp, zones, net.net_id, plane_via_size, plane_via_drill,
                clearance, hole_to_hole_clearance, routing_layers, other_pads,
                pcb_data.vias, pcb_data.segments)
            tried = 0
            for vx, vy in spots:
                if tried >= MAX_CANDIDATES:
                    break
                tried += 1
                routing_obs = get_routing_obs(net.net_id, pad_layer)
                seg_dicts = route_via_to_pad(
                    (vx, vy), pad, pad_layer, net.net_id, routing_obs, config)
                if seg_dicts is None:
                    continue
                stub_segs = [Segment(start_x=s['start'][0], start_y=s['start'][1],
                                     end_x=s['end'][0], end_y=s['end'][1],
                                     width=s['width'], layer=s['layer'],
                                     net_id=s['net_id']) for s in seg_dicts]
                if not all(_stub_clean(st, clearance, routing_layers, other_pads,
                                       pcb_data.vias, pcb_data.segments)
                           for st in stub_segs):
                    continue
                # Commit: append real objects (GUI delta) + record dicts.
                cand = Via(x=vx, y=vy, size=plane_via_size, drill=plane_via_drill,
                           layers=['F.Cu', 'B.Cu'], net_id=net.net_id)
                pcb_data.vias.append(cand)
                pcb_data.segments.extend(stub_segs)
                new_vias.append({'x': vx, 'y': vy, 'size': plane_via_size,
                                 'drill': plane_via_drill, 'layers': ['F.Cu', 'B.Cu'],
                                 'net_id': net.net_id})
                new_segs.extend(seg_dicts)
                routing_obs_cache.pop((net.net_id, pad_layer), None)  # stub added
                escaped += 1
                touched_nets.add(net_name)
                placed = True
                if verbose:
                    print(f"  escaped {pad.component_ref}.{pad.pad_number} {net_name} "
                          f"-> via ({vx:.2f},{vy:.2f}), {len(stub_segs)} seg(s)")
                break
            if not placed and verbose:
                print(f"  FAILED {pad.component_ref}.{pad.pad_number} {net_name} "
                      f"({len(spots)} clean spot(s), none routable)")

    summary = {'escaped_pads': escaped, 'attempted_pads': attempted,
               'vias': len(new_vias), 'plane_nets': sorted(touched_nets),
               'plane_via_size': plane_via_size, 'plane_via_drill': plane_via_drill}
    return new_vias, new_segs, summary


def _apply_to_pcb(pcb_data, new_vias, new_segs):
    for v in new_vias:
        pcb_data.vias.append(Via(x=v['x'], y=v['y'], size=v['size'], drill=v['drill'],
                                 layers=v['layers'], net_id=v['net_id']))
    for s in new_segs:
        pcb_data.segments.append(Segment(start_x=s['start'][0], start_y=s['start'][1],
                                         end_x=s['end'][0], end_y=s['end'][1],
                                         width=s['width'], layer=s['layer'],
                                         net_id=s['net_id']))


def escape_planes_to_file(in_path: str, out_path: str, *, track_width: float,
                          clearance: float, via_size: float, via_drill: float,
                          hole_to_hole_clearance: float = 0.25,
                          plane_via_size: Optional[float] = None,
                          plane_via_drill: Optional[float] = None,
                          board_path: Optional[str] = None,
                          verbose: bool = False) -> Dict:
    """Escape stranded fine-pitch plane pads and write the result.  No-op
    pass-through when there is nothing to escape.  The escape via defaults to
    ``plane_via_for_board`` on ``board_path``'s (else ``in_path``'s) own rules
    (SilkRoute #1913)."""
    pcb = parse_kicad_pcb(in_path)
    new_vias, new_segs, summary = escape_planes_inplace(
        pcb, track_width=track_width, clearance=clearance, via_size=via_size,
        via_drill=via_drill, hole_to_hole_clearance=hole_to_hole_clearance,
        plane_via_size=plane_via_size, plane_via_drill=plane_via_drill,
        board_path=board_path or in_path, verbose=verbose)
    if not new_vias and not new_segs:
        if in_path != out_path:
            shutil.copyfile(in_path, out_path)
        return summary
    # Append the new copper to the board text via the writer.
    from kicad_writer import add_tracks_and_vias_to_pcb
    add_tracks_and_vias_to_pcb(in_path, out_path, new_segs, new_vias)
    return summary


def add_plane_via_args(ap) -> None:
    """``--plane-via-size`` / ``--plane-via-drill``: the fine-pitch escape via."""
    ap.add_argument("--plane-via-size", type=float, default=None,
                    help="Fine-pitch escape via diameter (mm). Default: the fab "
                         "fine-via floor raised to the board's min via diameter "
                         "and min drill + 2 x min annular ring")
    ap.add_argument("--plane-via-drill", type=float, default=None,
                    help="Fine-pitch escape via drill (mm). Default: the fab "
                         "fine-via drill raised to the board's min through-hole")


def main():
    ap = argparse.ArgumentParser(
        description="Escape stranded fine-pitch plane pads to their pour with "
                    "staggered outward vias (run after stitch_planes). No-op if "
                    "the board has no pours or nothing is stranded.")
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--track-width", type=float, default=0.15)
    ap.add_argument("--clearance", type=float, default=0.15)
    ap.add_argument("--via-size", type=float, default=0.45)
    ap.add_argument("--via-drill", type=float, default=0.25)
    ap.add_argument("--hole-to-hole-clearance", type=float, default=0.25)
    add_plane_via_args(ap)
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    t0 = time.time()
    summary = escape_planes_to_file(
        args.input, args.output, track_width=args.track_width,
        clearance=args.clearance, via_size=args.via_size, via_drill=args.via_drill,
        hole_to_hole_clearance=args.hole_to_hole_clearance,
        plane_via_size=args.plane_via_size, plane_via_drill=args.plane_via_drill,
        verbose=args.verbose)
    summary['total_time'] = round(time.time() - t0, 1)
    if summary['attempted_pads'] == 0:
        print("plane_escape: no stranded fine-pitch plane pads -> no-op")
    else:
        print(f"plane_escape: escaped {summary['escaped_pads']}/{summary['attempted_pads']} "
              f"stranded pad(s) over {summary['plane_nets']} -> {summary['vias']} via(s)")
    print("ESCAPE_SUMMARY: " + json.dumps(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
