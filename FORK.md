# gchen19/KiCadRoutingTools — the `silkroute-0.22.1` line

This branch is **upstream `drandyhaas/KiCadRoutingTools` v0.22.1** plus this note, the five
SilkRoute tool files below, and two engine fixes (#2478, #2511, below). It is what the SilkRoute superproject pins as its
`references/KiCadRoutingTools` submodule (SilkRoute #1775; the previous pin was
`silkroute-0.22` = v0.22.0, #1450).

**Why v0.22.1 (SilkRoute #1775, 2026-09-28).** Same pre-route boards, routed
through SilkRoute's production backend and graded by KiCad's DRC in place:
parity with v0.22.0 on the ten bench boards, and solar_charger (stripped,
4 layers) 5 -> 1 unconnected (x2 reps). SilkRoute's KRT-facing tests: 890 pass
against it with KRT required. Upstream main (2026-09-28, untagged) was also
measured and not taken: worse on tps65263 (6/4 -> 7/7). Record:
`design/router_bench/2026-09-28-1775-krt-repin.md` in SilkRoute.

**What this line carries on top of the tag (SilkRoute #1609, 2026-09-29).** Five
standalone tool files in `py_tools/`, ported from the old `silkroute` line because
SilkRoute calls them and upstream never shipped them:

- `stitch_planes.py` and its fine-pitch escape `plane_escape.py`, which back
  SilkRoute's `stitch_planes` tool (#411 lane 2);
- `prune_orphan_stubs.py` and the single-net orphan model it gates on,
  `orphan_model.py` (vendored from the old fork's `check_orphan_stubs.py`,
  because upstream's own `py_tools/check_orphan_stubs.py` has no
  `find_net_orphans`); this is #411 lane 5;
- `qfp_dogbone_fanout.py`, SilkRoute's Freerouting fanout pre-pass.

These are **tools, not engine patches**. No upstream file is modified; each uses
`import _path` to reach `py_router/`. The only API adaptation is
`fab_floor_min`'s move from `list_nets` to `fab_tiers`.

**Board via rules (SilkRoute #1913).** `plane_escape`'s fine-pitch escape via
used to be the bare fab fine-via floor (0.25/0.15 mm) and `stitch_planes`'
stitch via a fixed 0.45/0.25, so a board declaring a larger minimum drill, via
or annular ring got `via_diameter` / `drill_out_of_range` / `annular_width`
from every via the stitch laid. Both are now raised to the board's own
`rules.min_via_diameter`, `min_through_hole_diameter` and
`min_via_annular_width` (sibling `.kicad_pro`) when not given explicitly;
`--plane-via-size` / `--plane-via-drill` set the escape via outright, and
`STITCH_SUMMARY.via_geometry` reports what was used. A board that declares
nothing above the floor lays the same copper as before (checked uuid-blind
on `sonde_u` and `lvds_converter_dualclk_gnd` with no project).

**Strict escape placement (SilkRoute #2313).** `plane_escape` validated each
candidate via and stub with `check_drc`'s primitives at their default 5 %
grading slack (0.01 mm at a 0.2 mm rule), so it could lay copper KiCad's exact
DRC rejects: on `kit-dev-coldfire-xilinx_5213` a 0.6 mm escape via sat 0.1948 mm
from a QFP pad. Placement now calls the same primitives at zero tolerance
(`PLACE_MARGIN`); grading is unchanged. Tool file only, no engine change.

**No stub swap onto a FORBIDDEN layer (SilkRoute #2478).** The first engine
change on this line. `--layer-costs -1` documents a layer as an obstacle that
carries no routed copper, but the stub layer swaps never read it: on
`solar_charger` (In1.Cu / In2.Cu forbidden) the multi-point per-cluster
assignment moved Freerouting's VBUS stub from In2.Cu onto the In1.Cu GND plane
(3 tracks, 42 mm). `validate_single_swap` / `validate_swap` -- which every swap
path funnels through -- now refuse a forbidden destination, and the per-cluster
cover and common-layer collapse stop offering one
(`stub_layer_switching.layer_is_forbidden`,
`tests/test_2478_no_swap_onto_forbidden_layer.py`). A run with no negative
layer cost is unchanged.

**A stop file read after the main pass (SilkRoute #2566).** The second
engine change on this line. `KICAD_STOP_FILE` (checkpoint abort: skip the
remaining passes, write the board as it stands) was polled only between nets
of the single-ended loop, and the board is written only at the end of a run.
On a TFBGA-216 board (64 nets) the main pass had routed 56 nets when a 900 s
budget ran out inside the multi-point taps; the only option left was a kill,
and the kill threw the copper away. `route.batch_route` now checks the file at
every later phase boundary (`late_checkpoint_stop`: reroute loop, Phase 3,
#134 recovery, rescue, terminal escalation, cleanup), and hands a stop-aware
`cancel_check` (`stop_aware_cancel`) to Phase 3, the casualty reconcile, the
rescue and the terminal escalation, which already honour a cancel at net
boundaries without dropping landed copper. Phase 3 also skips a net's
optional retry ladders (rip-up, tap relocation, stub switch, seam re-ask) once
the stop is seen. A late stop still runs the casualty reconcile (restore-only
under the cancel); the single-ended stop keeps its old semantics. With no
`KICAD_STOP_FILE` set nothing changes
(`tests/test_2566_late_checkpoint_stop.py`).

**A stop file read inside a Phase 3 rip-up cascade (SilkRoute #2732).** The
third engine change on this line. #2566's stop reached Phase 3 only at net
boundaries, so a net already inside its rip-up cascade (rip a blocker, retry
the tap, re-route the victims, rip again for a victim) ran the cascade out
first -- NRST on the TFBGA-216 board spent 198 s there, longer than the
caller's grace window. `run_phase3_tap_routing` now parks its stop-aware
`cancel_check` on the state and the cascade frames poll it (`_cascade_stop`):
`try_phase3_ripup` starts no new cascade and checks before every rung, and on a
successful retry seen with the stop it DROPS the retry before the victims
re-route; `_retry_victim_main_with_ripup` checks before every rung; the victim
re-route skips its two ladders. A failed rung commits nothing, so each bail is
the existing restore path and puts back the exact pre-cascade copper. No stop
and no caller cancel: nothing changes (`tests/test_2732_cascade_stop.py`).

**Plane repair honours FORBIDDEN layers too (SilkRoute #2511).** The third
engine change, on top of #2566's. `repair_planes` (the in-run plane
finalize, #562) forwarded
`--layer-costs` (#658) but built its routing config with `GridRouteConfig`'s
2-layer default layer list, and `get_layer_costs()` is sized by
`config.layers`: on a 4-layer board it emitted 2 entries, so In1.Cu read
index 1 (forbidden by luck) and In2.Cu fell off the end into the Rust
router's 1.0x default. On `solar_charger` the region join for
TPS61235P_SW's split F.Cu pour went through In2.Cu (7 tracks), and VBUS /
GND / +VSYS repair copper landed there too. The config now carries the
engine's `routing_layers`
(`tests/test_2511_plane_repair_honours_forbidden_layers.py`). On 4+ layer
boards this also makes positive per-layer costs line up and lets `*.Cu`
pads expand onto every routed layer in the repair's obstacle maps.

**One honest tally across the plane finalize's nested sub-runs (SilkRoute
#2805).** A summary fix, not a routing change (the UFBGA-81 fixture's stdout
is byte-identical apart from the scope stamp and the MIN line). Run as a script,
route.py is `__main__`, and repair_planes' `from route import batch_route`
loaded a second copy of the module with its own empty summary sink and its own
#562 finalize depth: the finalize's "immediate reconnect" stamped its one-net
JSON_SUMMARY `scope: "run"` and reset the run's protected-net record. And
`merge_summaries` took `successful` last-wins, so JSON_SUMMARY_MIN reported a
reconciled run's LAST lap (`routed: 0` with 22 of 32 nets routed). The sink,
the reconcile-raised flag and the finalize depth now live in `route_summary`
(one state for both copies, as the GUI front always had); a sub-run inside the
finalize stamps `scope: "nested"`, which wins no state key in the merge and
folds per net where no later pass re-classified the net; and the merged
`successful` / `failed` are recounted from the absolute per-net failure state
(`tests/test_2805_nested_summary_scope.py`).

**Run as a script, route.py is one module (SilkRoute #2896).** Hardening
after #2805, not a routing change. Mid-routing, plane_pad_tap -> route_planes'
top-level `from route import _dump_engine_config` (and repair_planes' `from
route import batch_route`) loaded a second copy of `__main__` under the name
`route`; #2805 moved the state that diverged into `route_summary`, and the
#2855 audit found nothing else that differs today, but the next module global
or `batch_route.<attr>` would split again. route.py now aliases
`sys.modules['route']` to `__main__` at its script entry, before any import,
so the CLI uses one module object as the GUI front always has. The one
constraint it adds is the GUI's own: nothing in route.py's top-level import
chain may `from route import`
(`tests/test_2896_script_route_is_main.py`).

**The width neck honours the net's rule minimum (SilkRoute #2860).**
`neck_wide_segments_grazing_pads` narrowed every wide segment grazing a
foreign pad's bounding circle to the layer default (the Default class width),
even when the net's own `.kicad_dru` declared `(constraint track_width (min
...))` above it: on SilkRoute's #2641 impedance board (RF_FEED 0.35 mm,
USB_D+/- 0.266 mm) that was 8 KiCad `track_width` errors for grazes KiCad did
not see. The neck width is now the layer default raised to
`config.rules.floor('track_width', net, layer)`; a segment already at its
floor is left for the DRC report (`tests/test_2860_neck_respects_rule_floor.py`).
A board without a width rule above the Default necks exactly as before.

**The other neck passes honour it too (SilkRoute #2876).** Four more sites
narrowed a track without the net's rule floor: the diff-pair partner neck
(`_neck_pair_partner_grazes`, floored at the bare fab minimum -- a 0.266 mm
USB pair could be necked to 0.127), the terminal-graze neck
(`_neck_terminal_grazes`, whose #530 floor was resolved with `layer=None`, so
a layer-conditioned rule never raised it), the graze-prune soft-joint neck in
`prune_grazing_segments` (fab minimum only; `cleanup_pipeline` now passes
`config`), and the routing-time neck-down width (`_neck_width_for_net`, no
floor at all). The three graze rescues floor at `config.track_floor(net,
layer, fab)` (so `--escalation fab` still waives board floors, as #530
intends); the design neck-down floors at the rule min always, like #2860
(`tests/test_2876_neck_passes_respect_rule_floor.py`).

**route_planes no longer necks or graze-prunes tap copper (SilkRoute #2909).**
Since the #562 bare-pour change `create_plane` draws no tap segments -- every
pad that needs a tap is deferred to the route step's pour-launch and in-run
plane finalize -- so `_finalize_plane_copper`'s tap neck
(`_neck_plane_segments`, floored at the fab/rule min by #2898) and its
`cleanup_plane_taps_grazing` call only ever saw an empty list. Both are gone;
the finalize keeps the same-net via merge and the soft-joint close. The tap
copper the route step lays is necked by `_neck_terminal_grazes`,
`prune_grazing_segments` and `neck_wide_segments_grazing_pads`, all floored at
the net's rule min (#2860/#2876); `tests/test_2898_plane_neck_rule_floor.py`
now pins that floor on the terminal neck and that the plane finalize draws and
necks nothing. repair_planes keeps its own `cleanup_plane_taps_grazing` call.

**The BGA channel engine keeps --clearance to its own balls (SilkRoute #3024).**
The channel engine's pad guards (#123) checked only other components' pads.
On a 0.8 mm pitch, 0.5 mm-ball array at 0.2 / 0.15 there is no room for a
channel run between two ball rows (0.3 mm gap, 0.5 mm needed), yet the engine
laid them on the balls' own layer about 0.05 mm from the balls and counted
them as escaped. The #288 (channel vs under-pad) and #129 (escape priority)
comparisons read those counts, so on SilkRoute's fixture a a grazing channel
result beat a clean under-pad one: 26 of 35 escapes shipped instead of 33.
`bga_fanout/own_ball_clearance.py` now grades every written track against the
BGA's own other-net balls with check_drc's exact pad-segment geometry and
drops a grazing route (its tracks and via-in-pad, a diff pair together), so
the comparisons count only escapes that pass clearance. SilkRoute's default
fixture boards fan to identical copper on both pins
(`tests/test_3024_channel_own_ball_clearance.py`).

**External soft-cost regions, `--soft-costs <json>` (SilkRoute #220).** A
routing intent written outside KRT (SilkRoute's `route_with_intent`) can name
corridors (cheap for their own nets: every other net pays) and soft keep-outs
(a cost for the nets they name). `py_router/intent_costs.py` reads the file
once per process, rasterizes each region per (grid step, layer stack), and
`global_plan.add_plan_source` folds them into the ghost-cost dict first, so
all three routing-context build sites price them through the same
`merge_track_proximity_costs` pass the global plan's reservations use (keys
`('intent', i)`). With no file the fold is the identity: a run without the
flag lays the same copper as before (checked on a D3 board against
5b913024: only the tracks' random uuids differ). The rows are int32, the dtype the Rust
batch call takes. A region's boundary counts as inside, so a centreline
cannot run along its edge. A corridor keeps charging other nets after its
owners are routed (#355), unlike a global-plan reservation. Octolinear smoothing, which otherwise ignores
soft costs, refuses a connector that crosses a region charging its net
(`intent_costs.segment_charged`): without that it straightened the router's
detours straight back through the region (`tests/test_220_soft_costs.py`).

**No track on a layer SET, one surface walk per net (SilkRein #770).** The
vialess surface rescue of the BGA fanout (`_surface_gap_escape`) took the first
`.Cu` entry of a ball's own layer list as the track layer. For a drilled pad
that is the wildcard `*.Cu`, and it walked once per dropped BALL from the net's
first pad, so a QFN with 13 ringless GND thermal vias (15 dropped GND pads) got
15 copies of a GND track on `(layer "*.Cu")` (via the net rescue's fanout rung)
and KiCad refused the board. The rescue now skips drilled pads (the barrel already reaches every
layer) and balls that already carry the net's copper, walks each net once, and
takes its layer from `net_queries.pad_track_layer`, as do the bare-pad tap in
`net_rescue` and the via-graze bridge in `close_soft_joints`. The writer
(`generate_segment_sexpr`, `generate_via_sexpr`, `modify_segment_layers`) raises
`ValueError` on a wildcard layer (`kicad_writer.require_real_layer`). A thermal
array the rescue cannot serve is reported as dropped, where it used to count as
escaped (`tests/test_770_no_wildcard_track_layer.py`,
`tests/test_770_route_no_wildcard_layer_e2e.py`).

The older `silkroute` branch (0.18.2 + 51 fork commits: `--negotiate`,
shove-lite, escape-scoped clearance, plane via-stitch, via-graze legalize,
`bench/`) stays as history. Its capabilities were either shipped upstream in
a different form (global planning #589 / PathFinder history congestion #590
supersede `--negotiate`; KiCad-standard design rules #530 + `--escalation`
supersede the fab-floor pins and the sub-clearance ladder) or are not used by
SilkRoute. The KRT-vs-Freerouting bench now lives in SilkRoute as
`kicad_mcp/scripts/router_bench.py` (#1449), against the same pre-route board,
graded by KiCad's own DRC in place.

Rules for this line: track upstream tags; do not carry engine patches here —
file them upstream and re-pin. Never open issues or PRs against
`drandyhaas/KiCadRoutingTools` from an automated session without a human.
