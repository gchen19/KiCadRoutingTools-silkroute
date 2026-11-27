"""Channel-engine copper vs the BGA's OWN other-net balls (SilkRoute #3024).

The channel engine's foreign-pad guards (`route_clear_of_foreign_pads`,
`clear_escapes_of_foreign_pads`, #123) look only at OTHER components' pads.
The BGA's own balls were never checked, on the assumption that a channel
between two ball rows always fits a track. It does not on a tight array: on a
0.8 mm pitch with 0.5 mm balls the gap between rows is 0.3 mm, and a 0.2 mm
track at 0.15 mm clearance needs 0.5 mm. The engine still laid those channel
runs on the balls' own layer, about 0.05 mm from the neighbouring balls.

It also counted them as escaped. Both engine comparisons in
`_generate_bga_fanout_core` (channel vs under-pad, #288, and single pass vs
escape priority, #129) compare dropped-ball counts, so a channel result full of
sub-clearance runs could beat an under-pad result that was clean. Downstream
tools refuse those runs, so the "winning" result shipped fewer escapes
(SilkRoute #3024: fixture a, 33 -> 26).

`drop_routes_grazing_own_balls` grades every written track against the BGA's
own balls on other nets, at the clearance the run was given, using check_drc's
exact pad-segment geometry. A route with a grazing track is dropped the same
way #123 drops one (its tracks and its via-in-pad), so the drop counts the
comparisons read are counts of escapes that pass clearance.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Dict, List, Sequence, Set, Tuple

# Same tolerance check_drc grades with (5 % of clearance): a run the DRC would
# pass is never dropped here.
_CLEARANCE_MARGIN = 0.05
_BUCKET_MM = 1.0


def _bucket(x: float, y: float) -> Tuple[int, int]:
    return int(x // _BUCKET_MM), int(y // _BUCKET_MM)


def _pad_index(pads) -> Dict[Tuple[int, int], List]:
    index: Dict[Tuple[int, int], List] = defaultdict(list)
    for pad in pads:
        index[_bucket(pad.global_x, pad.global_y)].append(pad)
    return index


def _pads_near(index, track: Dict, reach: float):
    (x1, y1), (x2, y2) = track['start'], track['end']
    bx0, by0 = _bucket(min(x1, x2) - reach, min(y1, y2) - reach)
    bx1, by1 = _bucket(max(x1, x2) + reach, max(y1, y2) + reach)
    for bx in range(bx0, bx1 + 1):
        for by in range(by0, by1 + 1):
            yield from index.get((bx, by), ())


def grazing_track_hits(tracks: Sequence[Dict], own_pads, clearance: float,
                       routing_layers: List[str]) -> List[Tuple[Dict, object, float]]:
    """(track, ball, overlap_mm) for every track within `clearance` of an own
    ball on another net, on a layer that ball occupies."""
    from check_drc import check_pad_segment_overlap
    from kicad_parser import Segment
    if not tracks or not own_pads:
        return []
    index = _pad_index(own_pads)
    max_half = max(max(p.size_x, p.size_y) for p in own_pads) / 2.0
    hits = []
    for t in tracks:
        if t.get('is_existing'):
            continue
        reach = max_half + t['width'] / 2.0 + clearance
        seg = Segment(start_x=t['start'][0], start_y=t['start'][1],
                      end_x=t['end'][0], end_y=t['end'][1],
                      width=t['width'], layer=t['layer'], net_id=t['net_id'])
        for pad in _pads_near(index, t, reach):
            if pad.net_id == t['net_id']:
                continue
            bad, overlap, _pt = check_pad_segment_overlap(
                pad, seg, clearance, routing_layers,
                clearance_margin=_CLEARANCE_MARGIN)
            if bad:
                hits.append((t, pad, overlap))
    return hits


def drop_routes_grazing_own_balls(routes: List, tracks: List[Dict],
                                  vias_to_add: List[Dict], own_pads,
                                  clearance: float, routing_layers: List[str],
                                  net_names: Dict[int, str]):
    """Drop every route whose copper grazes one of the BGA's own other-net balls.

    Mutates `routes`, `tracks` and `vias_to_add` in place. A diff-pair leg takes
    its partner with it (a half pair is not an escape). Returns
    (dropped_balls, lost_nets): `dropped_balls` is one "NET ball N (against M)"
    label per dropped route, `lost_nets` the net names left with no route at
    all -- the caller adds those to failed_nets, as #123 does.
    """
    from bga_fanout.types import route_uid as _ruid
    hits = grazing_track_hits(tracks, own_pads, clearance, routing_layers)
    if not hits:
        return [], []
    by_uid = {_ruid(r): r for r in routes}
    bad_uids: Set[int] = set()
    against: Dict[int, str] = {}
    for t, pad, _ov in hits:
        uid = t.get('route_uid')
        # A track without a route_uid cannot be traced to one ball: drop
        # every route on its net rather than ship the graze.
        uids = [uid] if uid in by_uid else \
            [u for u, r in by_uid.items() if r.net_id == t['net_id']]
        for u in uids:
            bad_uids.add(u)
            against.setdefault(u, str(pad.pad_number))
    bad_pairs = {by_uid[u].pair_id for u in bad_uids if by_uid[u].pair_id}
    for r in routes:
        if r.pair_id and r.pair_id in bad_pairs:
            bad_uids.add(_ruid(r))
    if not bad_uids:
        return [], []
    dropped = [r for r in routes if _ruid(r) in bad_uids]
    bad_vias = {(r.net_id, round(r.pad_pos[0], 3), round(r.pad_pos[1], 3))
                for r in dropped}
    tracks[:] = [t for t in tracks if t.get('route_uid') not in bad_uids]
    vias_to_add[:] = [v for v in vias_to_add
                      if (v['net_id'], round(v['x'], 3), round(v['y'], 3))
                      not in bad_vias]
    routes[:] = [r for r in routes if _ruid(r) not in bad_uids]
    surviving = {r.net_id for r in routes}
    labels = []
    lost = []
    for r in dropped:
        nm = net_names.get(r.net_id) or (r.pad.net_name if r.pad else None) \
            or f"net{r.net_id}"
        ball = r.pad.pad_number if r.pad else '?'
        why = against.get(_ruid(r))
        labels.append(f"{nm} ball {ball}" + (f" (against {why})" if why else ""))
        if r.net_id not in surviving and nm not in lost:
            lost.append(nm)
    return labels, lost
