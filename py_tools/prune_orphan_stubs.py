#!/usr/bin/env python3
"""Connectivity-model-aware orphan-stub prune (research doc 01 / issue #84).

An orphan stub is a dead-end track branch that connects to nothing. The naive
prune ("remove every degree-1 non-anchor endpoint") REGRESSES connectivity
(measured: 13 -> 27 issues on kit-dev) because the lint's heuristic model is
weaker than the real connectivity model:

  1. exact-float degree counting splits a real tolerant junction into two
     degree-1 ends and prunes it;
  2. a track legitimately ending on a large pad's edge is >0.15mm from the pad
     CENTRE and gets mis-flagged;
  3. a track ending in a same-net zone is connected via the pour.

This tool fixes all three by:

  * SELECTING candidates with a *tolerant* node-merge leaf-trim (real junctions
    merge to degree>=2) plus pad-EXTENT / via / zone-fill anchors, and
  * PROVING safety by re-running the production connectivity model
    (check_connected.check_net_connectivity) on the pruned net and requiring the
    pad-to-pad reachability PARTITION to be byte-identical. The real checker is
    the arbiter, so there is no second, divergent connectivity model.

Accepted segments are removed by uuid via lossless S-expr text deletion.

Usage:
    python prune_orphan_stubs.py in.kicad_pcb [out.kicad_pcb] [--overwrite]
                                 [--net NET] [--dry-run] [--verbose]
"""

#: #937 registry: which door(s) show this tool, and whether it changes
#: the board. Read by krt_registry.py -- by AST, never imported.
KRT_TOOL = {'scope': ['routing'], 'kind': 'actor'}

import argparse
import math
import sys
from collections import defaultdict
from typing import Dict, List, Optional, Set, Tuple

import _path  # noqa: F401  (#1609 port: the engine modules live in ../py_router)

from kicad_parser import parse_kicad_pcb           # noqa: E402
from geometry_utils import UnionFind                # noqa: E402
from check_connected import check_net_connectivity, point_in_polygon  # noqa: E402
from net_queries import expand_pad_layers           # noqa: E402

TOL = 0.02  # base connection tolerance (mm) — matches check_connected default
ORPHAN_LAYERS = ['F.Cu', 'B.Cu', 'In1.Cu', 'In2.Cu']  # mirrors check_orphan_stubs


# --------------------------------------------------------------------------- #
# graph helpers
# --------------------------------------------------------------------------- #
def _copper_layers(segments, vias, pads, zones) -> List[str]:
    """Mirror check_net_connectivity's copper-layer detection + ordering."""
    s = set()
    for seg in segments:
        if seg.layer.endswith('.Cu'):
            s.add(seg.layer)
    for via in vias:
        for layer in (via.layers or ()):
            if layer.endswith('.Cu'):
                s.add(layer)
    for pad in pads:
        for layer in pad.layers:
            if layer.endswith('.Cu') and not layer.startswith('*'):
                s.add(layer)
    for zone in zones:
        if zone.layer.endswith('.Cu'):
            s.add(zone.layer)

    def key(layer):
        if layer == 'F.Cu':
            return (0, 0)
        if layer == 'B.Cu':
            return (2, 0)
        if layer.startswith('In') and layer.endswith('.Cu'):
            try:
                return (1, int(layer[2:-3]))
            except ValueError:
                return (1, 999)
        return (3, 0)

    return sorted(s, key=key) or ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu']


def _qkey(x: float, y: float, layer: str, q: float) -> Tuple[int, int, str]:
    return (round(x / q), round(y / q), layer)


def _is_anchored(x: float, y: float, layer: str,
                 pad_disks, via_pts, zones_by_layer) -> bool:
    """A node is anchored if a track may legitimately terminate there:
    on a pad's extent, at a via, or inside a same-net zone fill."""
    # pad extent (doc 01 fix #2): disk of radius hypot(sx,sy)/2 around pad centre
    for (px, py, r, players) in pad_disks:
        if layer in players and (x - px) ** 2 + (y - py) ** 2 <= r * r:
            return True
    # via: a track carried to another layer is not a dead end
    for (vx, vy, vr, vlayers) in via_pts:
        if layer in vlayers and (x - vx) ** 2 + (y - vy) ** 2 <= vr * vr:
            return True
    # zone fill (doc 01 fix #2): outline containment (conservative proxy)
    for zone in zones_by_layer.get(layer, ()):
        if point_in_polygon(x, y, zone.polygon):
            return True
    return False


def select_candidate_stubs(net_id, segments, vias, pads, zones,
                           verbose=False) -> Set[str]:
    """Return the set of segment uuids that form anchorless dead-end stubs.

    Tolerant node-merge + iterative leaf-trim. Conservative: when in doubt it
    UNDER-prunes (the oracle gate is the real safety net)."""
    if not segments:
        return set()

    copper = _copper_layers(segments, vias, pads, zones)
    copper_set = set(copper)

    # --- anchors -----------------------------------------------------------
    pad_disks = []
    for pad in pads:
        expanded = expand_pad_layers(pad.layers, copper)
        players = {l for l in expanded if l in copper_set}
        if not players:
            continue
        sx = getattr(pad, 'size_x', 0.0) or 0.0
        sy = getattr(pad, 'size_y', 0.0) or 0.0
        r = max(math.hypot(sx, sy) / 2.0, 0.25)  # extent disk; floor = old pad tol
        pad_disks.append((pad.global_x, pad.global_y, r, players))

    via_pts = []
    for via in vias:
        if via.layers and 'F.Cu' in via.layers and 'B.Cu' in via.layers:
            vlayers = set(copper)
        else:
            vlayers = set(via.layers or copper)
        vr = max(getattr(via, 'size', 0.6) / 2.0, TOL)
        via_pts.append((via.x, via.y, vr, vlayers))

    zones_by_layer = defaultdict(list)
    for zone in zones:
        zones_by_layer[zone.layer].append(zone)

    # --- tolerant node merge over segment endpoints ------------------------
    # node identity: endpoints within max(width/2, TOL) on the same layer merge,
    # so KRT's near-but-not-bit-exact junctions become degree>=2 (doc 01 fix #3).
    uf = UnionFind()
    buckets: Dict[Tuple[int, int, str], List[Tuple[int, int]]] = defaultdict(list)

    def endpoint_node(seg_idx, which, x, y, layer, width):
        ep = (seg_idx, which)
        uf.find(ep)  # register
        tol = max(width / 2.0, TOL)
        # search the 3x3 quantised neighbourhood at this segment's tolerance
        gx, gy = round(x / tol), round(y / tol)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for (ox, oy, oep) in buckets.get((gx + dx, gy + dy, layer), ()):
                    if abs(x - ox) <= tol and abs(y - oy) <= tol:
                        uf.union(ep, oep)
        buckets[(gx, gy, layer)].append((x, y, ep))
        return ep

    # store endpoints; also remember coords/layer per endpoint for anchor test
    ep_coord = {}
    for i, seg in enumerate(segments):
        a = endpoint_node(i, 0, seg.start_x, seg.start_y, seg.layer, seg.width)
        b = endpoint_node(i, 1, seg.end_x, seg.end_y, seg.layer, seg.width)
        ep_coord[a] = (seg.start_x, seg.start_y, seg.layer)
        ep_coord[b] = (seg.end_x, seg.end_y, seg.layer)

    # --- build node graph: node -> incident segment edges ------------------
    seg_nodes = {}        # seg_idx -> (node_a, node_b)
    node_segs = defaultdict(set)   # node -> {seg_idx}
    node_anchored = {}
    for i, seg in enumerate(segments):
        na = uf.find((i, 0))
        nb = uf.find((i, 1))
        seg_nodes[i] = (na, nb)
        if na != nb:                # ignore zero-length / self-loop segments
            node_segs[na].add(i)
            node_segs[nb].add(i)

    for node in node_segs:
        x, y, layer = ep_coord[node]
        node_anchored[node] = _is_anchored(x, y, layer, pad_disks, via_pts,
                                           zones_by_layer)

    # --- iterative leaf trim ----------------------------------------------
    removed: Set[int] = set()
    live_deg = {n: len(s) for n, s in node_segs.items()}
    work = [n for n in node_segs if not node_anchored[n] and live_deg[n] == 1]
    while work:
        node = work.pop()
        if node_anchored.get(node) or live_deg.get(node, 0) != 1:
            continue
        # the single live incident segment is a dead-end branch
        live = [s for s in node_segs[node] if s not in removed]
        if len(live) != 1:
            live_deg[node] = len(live)
            if len(live) == 1 and not node_anchored[node]:
                work.append(node)
            continue
        s = live[0]
        removed.add(s)
        live_deg[node] = 0
        # the far node of this segment loses a degree -> may become a new leaf
        na, nb = seg_nodes[s]
        far = nb if na == node else na
        live_deg[far] = max(0, live_deg.get(far, 0) - 1)
        if not node_anchored.get(far) and live_deg[far] == 1:
            work.append(far)

    uuids = {segments[i].uuid for i in removed if segments[i].uuid}
    if verbose and removed:
        print(f"    net {net_id}: {len(removed)} candidate stub segment(s)")
    return uuids


# --------------------------------------------------------------------------- #
# safety oracle
# --------------------------------------------------------------------------- #
def _net_orphan_count(pads, vias, segments, zones=()) -> int:
    """Orphan-stub count for one net. Delegates to the SAME enriched detector the
    published lint uses (check_orphan_stubs.find_net_orphans) so the prune gate
    measures the real metric — not the legacy centre-only proxy, which was blind
    to pad extents, zone pours, T-junctions and tolerant junctions and so
    over-counted load-bearing copper (one-model principle, backlog #3)."""
    from orphan_model import find_net_orphans
    res = find_net_orphans(pads, list(vias), list(segments), list(zones))
    return sum(len(v) for v in res.values())


def _partition(result) -> Set[frozenset]:
    """Equivalence classes of pad locations under the connectivity result.
    Root IDs differ run-to-run, so compare the GROUPING, not the ids."""
    groups = defaultdict(set)
    for loc, root in result['pad_components'].items():
        # loc = (x, y, layer, component_ref); key pad by (x,y,ref) layer-agnostic
        groups[root].add((round(loc[0], 4), round(loc[1], 4), loc[3]))
    return {frozenset(v) for v in groups.values()}


def prune_safe_for_net(net_id, segments, vias, pads, zones,
                       verbose=False) -> Tuple[Set[str], bool]:
    """Return (accepted_uuids, gate_passed). Empty set if nothing to prune or
    the prune would change pad reachability."""
    cand = select_candidate_stubs(net_id, segments, vias, pads, zones, verbose)
    if not cand:
        return set(), True

    before = check_net_connectivity(net_id, segments, vias, pads, zones, TOL)
    before_orphans = _net_orphan_count(pads, vias, segments, zones)
    kept = [s for s in segments if s.uuid not in cand]
    after = check_net_connectivity(net_id, kept, vias, pads, zones, TOL)
    after_orphans = _net_orphan_count(pads, vias, kept, zones)

    reach_ok = (before['connected'] == after['connected']
                and _partition(before) == _partition(after))
    # the published metric must never get WORSE (zone-redundant ground/power
    # tracks can be "safely" removable yet expose new dangling ends — reject).
    orphan_ok = after_orphans <= before_orphans

    if reach_ok and orphan_ok:
        return cand, True
    if verbose:
        why = 'reachability' if not reach_ok else f'orphans {before_orphans}->{after_orphans}'
        print(f"    net {net_id}: REJECTED ({len(cand)} cand) — {why} would worsen")
    return set(), False


# --------------------------------------------------------------------------- #
# lossless text-level removal by uuid
# --------------------------------------------------------------------------- #
def remove_segments_by_uuid(text: str, uuids: Set[str]) -> Tuple[str, int]:
    """Delete each `(segment ... (uuid "X"))` block whose uuid is in `uuids`,
    by balanced-paren scanning. Everything else is left byte-for-byte intact."""
    if not uuids:
        return text, 0
    out = []
    i = 0
    n = len(text)
    removed = 0
    token = '(segment'
    while i < n:
        j = text.find(token, i)
        if j == -1:
            out.append(text[i:])
            break
        # copy everything up to the segment start
        out.append(text[i:j])
        # find the balanced end of this (segment ...) block
        depth = 0
        k = j
        while k < n:
            c = text[k]
            if c == '(':
                depth += 1
            elif c == ')':
                depth -= 1
                if depth == 0:
                    k += 1
                    break
            k += 1
        block = text[j:k]
        uid = None
        u = block.find('(uuid')
        if u != -1:
            q1 = block.find('"', u)
            q2 = block.find('"', q1 + 1)
            if q1 != -1 and q2 != -1:
                uid = block[q1 + 1:q2]
        if uid in uuids:
            removed += 1
            # also swallow a single trailing newline left by the block
            if k < n and text[k] == '\n':
                k += 1
            # and drop the leading whitespace we already emitted on this line
            if out and out[-1].endswith(('\t', ' ')):
                out[-1] = out[-1].rstrip('\t ')
                if out[-1].endswith('\n'):
                    pass
        else:
            out.append(block)
        i = k
    return ''.join(out), removed


# --------------------------------------------------------------------------- #
# driver
# --------------------------------------------------------------------------- #
def prune_board(in_path: str, net_filter: Optional[str] = None,
                verbose: bool = False) -> Tuple[Set[str], Dict]:
    """Compute the safe prune set for a board. Returns (uuids, stats)."""
    pcb = parse_kicad_pcb(in_path)
    segs_by_net = defaultdict(list)
    for seg in pcb.segments:
        segs_by_net[seg.net_id].append(seg)
    vias_by_net = defaultdict(list)
    for via in pcb.vias:
        vias_by_net[via.net_id].append(via)
    zones_by_net = defaultdict(list)
    for zone in pcb.zones:
        zones_by_net[zone.net_id].append(zone)
    pads_by_net = pcb.pads_by_net

    accept: Set[str] = set()
    nets_pruned = 0
    nets_rejected = 0
    for net_id, segments in segs_by_net.items():
        if net_filter:
            name = pcb.nets[net_id].name if net_id in pcb.nets else ''
            if name != net_filter:
                continue
        uuids, ok = prune_safe_for_net(
            net_id, segments, vias_by_net.get(net_id, []),
            pads_by_net.get(net_id, []), zones_by_net.get(net_id, []), verbose)
        if uuids:
            accept |= uuids
            nets_pruned += 1
        elif not ok:
            nets_rejected += 1

    return accept, {
        'nets_pruned': nets_pruned,
        'nets_rejected': nets_rejected,
        'segments_total': len(pcb.segments),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('input', help='input .kicad_pcb')
    ap.add_argument('output', nargs='?', help='output path (default: <input>_pruned.kicad_pcb)')
    ap.add_argument('--overwrite', action='store_true', help='write back to input in place')
    ap.add_argument('--net', help='only prune this net')
    ap.add_argument('--dry-run', action='store_true', help='report only; write nothing')
    ap.add_argument('--verbose', '-v', action='store_true')
    args = ap.parse_args()

    print(f"Loading {args.input}...")
    accept, stats = prune_board(args.input, args.net, args.verbose)

    print(f"\nSafe orphan-stub prune:")
    print(f"  segments on board:   {stats['segments_total']}")
    print(f"  removable stubs:     {len(accept)}  "
          f"(across {stats['nets_pruned']} net(s))")
    if stats['nets_rejected']:
        print(f"  nets rejected by gate: {stats['nets_rejected']} "
              f"(prune would have changed reachability)")

    if args.dry_run or not accept:
        if not accept:
            print("\nNothing to prune.")
        return

    with open(args.input, 'r') as f:
        text = f.read()
    new_text, removed = remove_segments_by_uuid(text, accept)

    out = args.input if args.overwrite else (args.output or
          args.input.rsplit('.kicad_pcb', 1)[0] + '_pruned.kicad_pcb')
    with open(out, 'w') as f:
        f.write(new_text)
    print(f"\nRemoved {removed} segment(s) -> {out}")


if __name__ == '__main__':
    main()
