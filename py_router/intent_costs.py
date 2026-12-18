"""External soft-cost regions (``--soft-costs <json>``, SilkRoute #220).

A routing intent written outside KRT (SilkRoute's ``route_with_intent``) can
ask for two kinds of soft region:

* **corridor** -- cheap for its own nets (``owners``), a cost for every other
  net. KRT's ghost composition only adds non-negative costs, so "cheap for the
  owners" is said the one way it can be: every other net pays ``cost_mm``.
* **keepout** -- a cost for the nets it names (``applies_to``), or for every
  net when ``applies_to`` is null.

They are folded into the same ``merge_track_proximity_costs`` ghost dict the
global plan's corridor reservations use (``global_plan.add_plan_source``
calls :func:`add_intent_source` first), so every routing-context build site
gets them without its own hook. Keys are ``('intent', i)``.

File format (JSON)::

    {"regions": [{"name": "...", "kind": "corridor" | "keepout",
                  "layers": ["F.Cu"] | ["*"],
                  "polygon_mm": [[x, y], ...],
                  "cost_mm": 1.0,
                  "owners": ["NET", ...],
                  "applies_to": ["NET", ...] | null}]}

Units: ``cost_mm`` is a mm-equivalent per-cell cost, converted with
``config.cell_cost`` like every other proximity knob. A cell is in a region
when its centre (``gx * grid_step``, ``gy * grid_step``) is inside the polygon
or on its boundary.

The regions are process-global (:func:`load`): ``batch_route`` re-enters
itself for reconcile and repair sub-runs, and those must price the same
regions. Rasterized rows are cached per ``(grid_step, layers)``.
"""
from __future__ import annotations

import json

import numpy as np

_REGIONS: list = []          # [{kind, layers, polygon, cost_mm, owners, applies_to}]
_ROWS: dict = {}             # (grid_step, layers tuple) -> {i: ndarray (N, 4)}


def clear():
    _REGIONS.clear()
    _ROWS.clear()


def load(path, pcb_data, verbose=True):
    """Read ``path`` and resolve its net names against ``pcb_data``'s nets.
    Returns the number of regions loaded. Unknown nets are dropped from a
    region's owner / payer list (and reported)."""
    clear()
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    by_name = {}
    for nid, net in pcb_data.nets.items():
        if net.name:
            by_name.setdefault(net.name, nid)
    unknown = set()

    def _ids(names):
        out = set()
        for n in names or ():
            if n in by_name:
                out.add(by_name[n])
            else:
                unknown.add(n)
        return frozenset(out)

    for r in doc.get("regions") or []:
        kind = r.get("kind")
        if kind not in ("corridor", "keepout"):
            raise ValueError(f"--soft-costs: region {r.get('name')!r} has kind "
                             f"{kind!r} (want corridor or keepout)")
        poly = [(float(x), float(y)) for x, y in r["polygon_mm"]]
        if len(poly) < 3:
            raise ValueError(f"--soft-costs: region {r.get('name')!r} needs >= 3 points")
        applies = r.get("applies_to")
        _REGIONS.append({
            "name": r.get("name", f"region{len(_REGIONS)}"),
            "kind": kind,
            "layers": tuple(r.get("layers") or ("*",)),
            "polygon": poly,
            "cost_mm": float(r.get("cost_mm", 1.0)),
            "owners": _ids(r.get("owners")),
            "applies_to": None if applies is None else _ids(applies),
        })
    if verbose:
        print(f"Soft-cost regions: {len(_REGIONS)} loaded from {path}"
              + (f" (unknown nets dropped: {sorted(unknown)})" if unknown else ""))
        for i, reg in enumerate(_REGIONS):
            who = (f"owners {len(reg['owners'])}" if reg["kind"] == "corridor"
                   else ("all nets" if reg["applies_to"] is None
                         else f"{len(reg['applies_to'])} net(s)"))
            print(f"  [soft-cost {i}] {reg['kind']} {reg['name']!r} on "
                  f"{','.join(reg['layers'])}, {reg['cost_mm']:g} mm-eq, {who}")
    return len(_REGIONS)


def _on_edge(x, y, poly, eps=1e-9):
    n = len(poly)
    for k in range(n):
        x1, y1 = poly[k]
        x2, y2 = poly[(k + 1) % n]
        if (min(x1, x2) - eps <= x <= max(x1, x2) + eps
                and min(y1, y2) - eps <= y <= max(y1, y2) + eps
                and abs((x2 - x1) * (y - y1) - (y2 - y1) * (x - x1)) <= eps * max(
                    1.0, abs(x2 - x1) + abs(y2 - y1))):
            return True
    return False


def _inside(x, y, poly):
    """Closed polygon test: a point on the boundary is inside, so a region's
    edge cells are priced and a centreline cannot run along its edge."""
    if _on_edge(x, y, poly):
        return True
    hit = False
    n = len(poly)
    for k in range(n):
        x1, y1 = poly[k]
        x2, y2 = poly[(k + 1) % n]
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            hit = not hit
    return hit


def rasterize(region, grid_step, layers, cell_cost):
    """``(layer_index, gx, gy, cost)`` rows for ``region``: int32, the dtype
    the Rust ``set_layer_proximity_batch`` takes (an int64 array upcasts the
    whole ``vstack`` in ``merge_track_proximity_costs`` and the call refuses it)."""
    if "*" in region["layers"]:
        lay_ids = list(range(len(layers)))
    else:
        lay_ids = [i for i, name in enumerate(layers) if name in region["layers"]]
    if not lay_ids:
        return np.empty((0, 4), dtype=np.int32)
    xs = [p[0] for p in region["polygon"]]
    ys = [p[1] for p in region["polygon"]]
    gx0, gx1 = round(min(xs) / grid_step), round(max(xs) / grid_step)
    gy0, gy1 = round(min(ys) / grid_step), round(max(ys) / grid_step)
    cells = [(gx, gy) for gx in range(gx0, gx1 + 1) for gy in range(gy0, gy1 + 1)
             if _inside(gx * grid_step, gy * grid_step, region["polygon"])]
    cost = min(int(cell_cost(region["cost_mm"])), int(np.iinfo(np.int32).max))
    if not cells or cost <= 0:
        return np.empty((0, 4), dtype=np.int32)
    out = np.empty((len(cells) * len(lay_ids), 4), dtype=np.int32)
    k = 0
    for lay in lay_ids:
        for gx, gy in cells:
            out[k] = (lay, gx, gy, cost)
            k += 1
    return out


def _rows_for(config):
    key = (round(float(config.grid_step), 9), tuple(config.layers))
    rows = _ROWS.get(key)
    if rows is None:
        rows = {i: rasterize(r, config.grid_step, config.layers, config.cell_cost)
                for i, r in enumerate(_REGIONS)}
        _ROWS[key] = rows
    return rows


def add_intent_source(ghosts, config, net_id, routed_net_ids=()):
    """Fold the loaded regions into a ghost dict for routing ``net_id``.

    A corridor is skipped for its own nets (owner exemption) and once all its
    owners are routed (their copper supersedes the reservation). A keep-out is
    skipped for a net it does not apply to. Returns the input unchanged when
    no region is loaded; like ``add_plan_source``, an empty result is None."""
    if not _REGIONS:
        return ghosts
    rows = _rows_for(config)
    done = set(routed_net_ids or ())
    merged = dict(ghosts) if ghosts else {}
    for i, reg in enumerate(_REGIONS):
        arr = rows.get(i)
        if arr is None or not len(arr):
            continue
        if reg["kind"] == "corridor":
            if net_id in reg["owners"] or (reg["owners"] and reg["owners"] <= done):
                continue
        elif reg["applies_to"] is not None and net_id not in reg["applies_to"]:
            continue
        merged[("intent", i)] = arr
    return merged or None


def charges(region, net_id):
    """Whether ``region`` charges ``net_id`` at all (routing state aside)."""
    if region["kind"] == "corridor":
        return net_id not in region["owners"]
    return region["applies_to"] is None or net_id in region["applies_to"]


def segment_charged(net_id, layer, x1, y1, x2, y2, step_mm=0.05):
    """Whether the centreline of segment (x1, y1)-(x2, y2) on ``layer`` passes
    through a loaded region that charges ``net_id``.

    For the post-route passes that move copper without A*: octolinear
    smoothing asks this so it cannot collapse a detour back through a region
    the router went around (SilkRoute #220). A corridor charges every
    non-owner here whatever has been routed: by smoothing time every owner
    is, and the routing-time exemption would make every corridor inert."""
    if not _REGIONS:
        return False
    L = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
    n = max(1, int(L / step_mm))
    pts = [(x1 + (x2 - x1) * k / n, y1 + (y2 - y1) * k / n) for k in range(n + 1)]
    for reg in _REGIONS:
        if not charges(reg, net_id):
            continue
        if "*" not in reg["layers"] and layer not in reg["layers"]:
            continue
        xs = [p[0] for p in reg["polygon"]]
        ys = [p[1] for p in reg["polygon"]]
        bx0, bx1, by0, by1 = min(xs), max(xs), min(ys), max(ys)
        if max(x1, x2) < bx0 or min(x1, x2) > bx1 or max(y1, y2) < by0 or min(y1, y2) > by1:
            continue
        if any(_inside(px, py, reg["polygon"]) for px, py in pts):
            return True
    return False
