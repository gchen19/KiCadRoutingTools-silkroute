# gchen19/KiCadRoutingTools — the `silkroute-0.22.1` line

This branch is **upstream `drandyhaas/KiCadRoutingTools` v0.22.1, unmodified**,
plus this note. It is what the SilkRoute superproject pins as its
`references/KiCadRoutingTools` submodule (SilkRoute #1775; the previous pin was
`silkroute-0.22` = v0.22.0, #1450).

**Why v0.22.1 (SilkRoute #1775, 2026-09-28).** Same pre-route boards, routed
through SilkRoute's production backend and graded by KiCad's DRC in place:
parity with v0.22.0 on the ten bench boards, and solar_charger (stripped,
4 layers) 5 -> 1 unconnected (x2 reps). SilkRoute's KRT-facing tests: 890 pass
against it with KRT required. Upstream main (2026-09-28, untagged) was also
measured and not taken: worse on tps65263 (6/4 -> 7/7). Record:
`design/router_bench/2026-09-28-1775-krt-repin.md` in SilkRoute.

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
