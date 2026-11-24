#!/usr/bin/env python3
"""Auto plane via-stitch: connect a routed board's pads to its EXISTING copper pours.

This is the post-route counterpart to negotiated recovery (`negotiated_route.py`).
After signals are routed, the power/plane nets (GND, +3.3V, SW, ...) still read as
massively disconnected because their pads only join *through* a filled pour, and
nothing drops a via from an off-pour-layer pad down to that pour.  Freerouting does
this stitch natively (it's plane-aware); KRT's standing route pipeline did not.

`stitch_planes` closes that gap WITHOUT creating any new copper pours: it reads the
pours already on the board, and for every net that owns a pour it places stitching
vias (and short MST taps) from that net's stranded pads to the existing fill, via
`route_planes.create_plane(skip_existing_zones=True)` -- the same shared engine the
`route_planes.py` CLI and the planes GUI already call.  Boards with no pours are a
clean no-op (the common case: most signal boards), so wiring this into the pipeline
is regression-safe by construction.

Two entry points, mirroring negotiated_route:
  - `stitch_planes_to_file(in, out, ...)`  -- file-based; used by route.py --stitch-planes + the bench.
  - `stitch_planes_inplace(pcb_data, ...)` -- in-memory; returns the new vias/segments/zones for the GUI.
"""

#: #937 registry: which door(s) show this tool, and whether it changes
#: the board. Read by krt_registry.py -- by AST, never imported.
KRT_TOOL = {'scope': ['routing', 'combined'], 'kind': 'actor'}

import argparse
import json
import shutil
import sys
import _path  # noqa: F401  (#1609 port: the engine modules live in ../py_router)
import time
from typing import Dict, List, Optional, Tuple

from kicad_parser import parse_kicad_pcb


def detect_plane_nets(pcb_data) -> Tuple[List[str], List[str]]:
    """Parallel (net_names, plane_layers) lists, one entry per existing copper pour.

    A net with pours on two layers (e.g. GND on B.Cu + In1.Cu) yields two entries,
    matching create_plane's one-net-per-layer convention.  Order is zone order so
    results are deterministic.
    """
    seen = set()
    net_names: List[str] = []
    plane_layers: List[str] = []
    for z in pcb_data.zones:
        layer = z.layer
        name = z.net_name
        if not name or not layer.endswith('.Cu'):
            continue
        key = (name, layer)
        if key in seen:
            continue
        seen.add(key)
        net_names.append(name)
        plane_layers.append(layer)
    return net_names, plane_layers


def _summary(net_names, plane_layers, res_tuple) -> Dict:
    vias, traces, pads_needing = res_tuple[0], res_tuple[1], res_tuple[2]
    return {
        'pours': len(net_names),
        'plane_nets': sorted(set(net_names)),
        'vias': vias,
        'traces': traces,
        'pads_needing_vias': pads_needing,
        'escaped_pads': 0,
        'escape_vias': 0,
    }


def stitch_planes_inplace(pcb_data, *, track_width: float, clearance: float,
                          via_size: float, via_drill: float,
                          hole_to_hole_clearance: float = 0.25,
                          grid_step: float = 0.1, verbose: bool = False,
                          plane_via_size: Optional[float] = None,
                          plane_via_drill: Optional[float] = None,
                          board_path: Optional[str] = None):
    """Stitch every existing pour's pads to it, on an in-memory PCBData (GUI path).

    Returns (new_vias, new_segments, zone_data, summary).  new_vias/new_segments are
    the stitching copper to add to the live board; zone_data is empty here because
    skip_existing_zones keeps the pours as-is.  No-op -> all empty when no pours.
    """
    net_names, plane_layers = detect_plane_nets(pcb_data)
    if not net_names:
        return [], [], [], {'pours': 0, 'plane_nets': [], 'vias': 0, 'traces': 0,
                            'pads_needing_vias': 0}

    from route_planes import create_plane  # lazy: pulls scipy/shapely via startup_checks
    res = create_plane(
        "", "", net_names, plane_layers,
        via_size=via_size, via_drill=via_drill, track_width=track_width,
        clearance=clearance, hole_to_hole_clearance=hole_to_hole_clearance,
        grid_step=grid_step, all_layers=list(pcb_data.board_info.copper_layers),
        pcb_data=pcb_data, return_results=True, dry_run=True,
        skip_existing_zones=True, verbose=verbose)
    # return_results 7-tuple: (vias, traces, pads_needing, new_vias, new_segs, zones, failed)
    new_vias, new_segments, zone_data = res[3], res[4], res[5]
    summary = _summary(net_names, plane_layers, res)

    # Fine-pitch plane-pad escape: recover stranded fine-pitch QFP pads that
    # create_plane left as islands (no room for a 0.45mm via at the pad), with a
    # fab-fine plane-drop via (via-in-pad or a short A*-routed stub). create_plane
    # already mutated pcb_data with its stitch copper, so escape sees it.
    from plane_escape import escape_planes_inplace
    e_vias, e_segs, e_sum = escape_planes_inplace(
        pcb_data, track_width=track_width, clearance=clearance,
        via_size=via_size, via_drill=via_drill,
        hole_to_hole_clearance=hole_to_hole_clearance,
        plane_via_size=plane_via_size, plane_via_drill=plane_via_drill,
        board_path=board_path, verbose=verbose)
    new_vias = list(new_vias) + e_vias
    new_segments = list(new_segments) + e_segs
    summary['escaped_pads'] = e_sum['escaped_pads']
    summary['escape_vias'] = e_sum['vias']
    return new_vias, new_segments, zone_data, summary


def stitch_planes_to_file(in_path: str, out_path: str, *, track_width: float,
                          clearance: float, via_size: float, via_drill: float,
                          hole_to_hole_clearance: float = 0.25,
                          grid_step: float = 0.1, verbose: bool = False,
                          plane_via_size: Optional[float] = None,
                          plane_via_drill: Optional[float] = None) -> Dict:
    """Auto-stitch existing pours and write the result. No-op pass-through if no pours.

    Used by route.py --stitch-planes and the benchmark.  Returns the summary dict.
    """
    pcb = parse_kicad_pcb(in_path)
    net_names, plane_layers = detect_plane_nets(pcb)
    if not net_names:
        if in_path != out_path:
            shutil.copyfile(in_path, out_path)
        return {'pours': 0, 'plane_nets': [], 'vias': 0, 'traces': 0,
                'pads_needing_vias': 0}

    from route_planes import create_plane
    res = create_plane(
        in_path, out_path, net_names, plane_layers,
        via_size=via_size, via_drill=via_drill, track_width=track_width,
        clearance=clearance, hole_to_hole_clearance=hole_to_hole_clearance,
        grid_step=grid_step, all_layers=list(pcb.board_info.copper_layers),
        skip_existing_zones=True, verbose=verbose)
    summary = _summary(net_names, plane_layers, res)

    # Fine-pitch plane-pad escape on the stitched board (no-op if nothing left).
    from plane_escape import escape_planes_to_file
    e_sum = escape_planes_to_file(
        out_path, out_path, track_width=track_width, clearance=clearance,
        via_size=via_size, via_drill=via_drill,
        hole_to_hole_clearance=hole_to_hole_clearance,
        plane_via_size=plane_via_size, plane_via_drill=plane_via_drill,
        board_path=in_path, verbose=verbose)
    summary['escaped_pads'] = e_sum['escaped_pads']
    summary['escape_vias'] = e_sum['vias']
    summary['via_geometry'] = {'via_size': via_size, 'via_drill': via_drill,
                               'plane_via_size': e_sum.get('plane_via_size'),
                               'plane_via_drill': e_sum.get('plane_via_drill')}
    return summary


def main():
    ap = argparse.ArgumentParser(
        description="Via-stitch a routed board's pads to its existing copper pours "
                    "(no new pours created). No-op if the board has no pours.")
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--track-width", type=float, default=0.15)
    ap.add_argument("--clearance", type=float, default=0.15)
    ap.add_argument("--via-size", type=float, default=None,
                    help="Stitch via diameter (mm). Default 0.45, raised to the "
                         "board's min via diameter / min drill + 2 x min ring")
    ap.add_argument("--via-drill", type=float, default=None,
                    help="Stitch via drill (mm). Default 0.25, raised to the "
                         "board's min through-hole")
    ap.add_argument("--hole-to-hole-clearance", type=float, default=0.25)
    ap.add_argument("--grid-step", type=float, default=0.1)
    from plane_escape import add_plane_via_args, board_via_floor, raise_to_board_floor
    add_plane_via_args(ap)
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    # SilkRoute #1913: an OMITTED stitch via is held to the board's own via
    # minimums (an explicit --via-size/--via-drill is honoured as asked). The
    # escape via gets the same treatment inside plane_escape.
    via_size, via_drill = args.via_size, args.via_drill
    if via_size is None or via_drill is None:
        floor = board_via_floor(args.input)
        dflt_size, dflt_drill = raise_to_board_floor(
            0.45 if via_size is None else via_size,
            0.25 if via_drill is None else via_drill, floor)
        via_size = dflt_size if args.via_size is None else via_size
        via_drill = dflt_drill if args.via_drill is None else via_drill

    t0 = time.time()
    summary = stitch_planes_to_file(
        args.input, args.output, track_width=args.track_width,
        clearance=args.clearance, via_size=via_size, via_drill=via_drill,
        hole_to_hole_clearance=args.hole_to_hole_clearance, grid_step=args.grid_step,
        verbose=args.verbose, plane_via_size=args.plane_via_size,
        plane_via_drill=args.plane_via_drill)
    summary['total_time'] = round(time.time() - t0, 1)
    if summary['pours'] == 0:
        print("stitch_planes: no copper pours on board -> no-op")
    else:
        print(f"stitch_planes: {summary['pours']} pour(s) over {summary['plane_nets']} "
              f"-> {summary['vias']} via(s), {summary['traces']} tap(s), "
              f"{summary['pads_needing_vias']} pad(s) needed vias")
    print("STITCH_SUMMARY: " + json.dumps(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
