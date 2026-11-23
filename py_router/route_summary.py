#!/usr/bin/env python3
"""One honest tally from route.py's one-or-two JSON_SUMMARY emissions.

route.py runs an end-of-run reconciliation pass exactly when the first pass left
failures. It self-invokes batch_route one level deep on the written board and
prints a SECOND JSON_SUMMARY, scoped to the retried nets, whose failure lists
route.py itself calls "the honest still-open set". Reading only the first summary
counts every reconciliation recovery as a failure.

This module owns that reduction, in two forms:

    merge_summaries(summaries, aborted)  -- from dicts, for an in-process caller
    merge_route_summaries(log)           -- from a log, for a subprocess caller

`route.py --json-out` uses the first (it has the dicts and knows whether the
reconciliation raised, so it needs neither a regex nor a marker string).
`place_route_loop.py` uses the second, because it only ever sees a log file.
Both were the same 110 lines in two places until they were not.
"""
import json
import os
import re
from typing import Dict, List, Optional

__all__ = ['merge_summaries', 'merge_route_summaries', 'summary_min',
           'write_summary_file', 'SUMMARY_RE', 'SUMMARY_MIN_RE',
           'RECONCILE_ABORTED', 'EFFORT_KEYS', 'NESTED_SCOPE', 'SUMMARY_SINK',
           'RECONCILE_RAISED', 'FINALIZE_DEPTH']

# ONE run's summary state lives HERE, not as route.py module globals
# (SilkRoute #2805). Run as a script, route.py is `__main__`, and the plane
# finalize's sub-runs (repair_planes: `from route import batch_route`) import a
# SECOND copy of it under the name `route`, with its own globals. That copy's
# sink was always empty, so its "immediate reconnect" summary claimed
# `scope: "run"`, reset the run's protected-net record, and never reached the
# merged tally; and the #562 finalize re-entry guard was invisible to it. Both
# copies import this module, so they share one sink, one raise flag and one
# finalize depth -- as the GUI front, which imports `route` once, always did.
#
# `--json-out` collects every JSON_SUMMARY this process emits -- the first pass,
# the plane finalize's nested sub-runs, and the reconciliation laps -- so the
# file carries ONE merged tally instead of whichever emission a reader scraped.
SUMMARY_SINK: List[Dict] = []
RECONCILE_RAISED = [False]
FINALIZE_DEPTH = [0]

# The scope a batch_route sub-run stamps when it runs INSIDE the plane finalize
# (a rip-casualty reconnect, a pad repair). Its summary covers the one or two
# nets it re-routed, so it is neither the run nor a reconciliation subset, and
# merge_summaries folds it per net instead of letting it win anything.
NESTED_SCOPE = 'nested'

SUMMARY_RE = re.compile(r'JSON_SUMMARY: (\{.*\})')

# The one-line compact tally route.py prints at the end of every OUTERMOST
# run (CLI and GUI alike): the merged verdict in <1KB, where the big
# JSON_SUMMARY lines run 6-20KB each with scope semantics the log has to warn
# about. The trailing colon-space differs from SUMMARY_RE's subject, so
# neither regex can eat the other.
SUMMARY_MIN_RE = re.compile(r'JSON_SUMMARY_MIN: (\{.*\})')

# route.py prints this from the except around its reconciliation self-invoke.
# The sub-run prints its JSON_SUMMARY BEFORE the board is written, so a summary
# followed by this marker advertises recoveries that may never have reached the
# file on disk.
RECONCILE_ABORTED = 'final reconciliation pass failed:'

# Counters that measure WORK DONE, so they add across passes. Everything else in
# a summary is state, and state is whatever the LAST pass measured.
EFFORT_KEYS = ('total_iterations', 'total_vias', 'total_time')


def _mp_name(entry) -> Optional[str]:
    return entry.get('net_name') if isinstance(entry, dict) else entry


def _failure_names(s: Dict) -> set:
    """Every net a summary holds open: the single-ended failure lists plus the
    multipoint ones."""
    names = set(s.get('failed_single') or [])
    names |= set(s.get('open_single') or [])
    names |= {_mp_name(d) for d in (s.get('failed_multipoint') or [])}
    return names


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _fold_nested(merged: Dict, nested: Dict, later: set) -> None:
    """Fold ONE nested sub-run's per-net verdicts into `merged`, in place.

    Each net it re-routed takes its word, unless a LATER pass (a reconciliation
    lap) classified that net again -- the later pass ran on the board the
    nested one left, so its word is newer. Every counter and every other net
    stays the passes'; the nested totals cover only its own one or two nets.
    """
    routed = set(nested.get('routed_single') or []) - later
    opened = _failure_names(nested) - later
    touched = routed | opened
    if not touched:
        return
    have = set(merged.get('routed_single') or [])
    merged['routed_single'] = ([n for n in (merged.get('routed_single') or [])
                                if n not in opened]
                               + sorted(routed - have))
    for key in ('failed_single', 'open_single'):
        if key in merged or key in nested:
            merged[key] = ([n for n in (merged.get(key) or [])
                            if n not in touched]
                           + [n for n in (nested.get(key) or [])
                              if n not in later])
    if 'failed_multipoint' in merged or 'failed_multipoint' in nested:
        merged['failed_multipoint'] = (
            [d for d in (merged.get('failed_multipoint') or [])
             if _mp_name(d) not in touched]
            + [d for d in (nested.get('failed_multipoint') or [])
               if _mp_name(d) not in later])


def _rebuild_routed(merged: Dict, passes: List[Dict]) -> None:
    """Re-derive `routed_single` from every pass, in place.

    `routed_single` used to be last-wins like any other state key, so a
    reconciled run's `--json-out` listed only the LAST lap's recoveries
    (SilkRoute #2854: an empty list on the UFBGA-81 fixture beside
    `successful: 22`). A lap re-routes only the nets left open, so its list
    is subset-scoped, while the failure lists are absolute (see
    _merge_passes). The run's routed nets are therefore every net the first
    pass classified -- routed or not -- plus every net a later pass routed,
    minus what is still open at the end. The first pass's failures count in
    because a net it left open that nothing holds open at the end was closed
    by somebody: a lap, or the finalize before a lap skipped it as "Already
    fully connected" (the same reasoning as _recount, so the list's length
    is the recounted `successful`). Order: first-seen, pass by pass.
    """
    if len(passes) < 2:
        return
    open_after = _failure_names(merged)
    first = passes[0]
    seen: List[str] = []
    for names in ([first.get('routed_single') or []]
                  + [sorted(_failure_names(first) - {None})]
                  + [p.get('routed_single') or [] for p in passes[1:]]):
        for n in names:
            if n not in open_after and n not in seen:
                seen.append(n)
    merged['routed_single'] = seen


def _uncounted_open(s: Dict) -> set:
    """The nets a pass holds open that its own `failed` does NOT count.

    A pass's `failed` is scoped to its --nets (route.py derives it as scope
    minus fully routed), but its failure lists also carry nets OUTSIDE that
    scope it broke on the way -- a reconciliation lap skips a net as "Already
    fully connected", rips it as a blocker, and the coverage gate reports it
    in `failed_multipoint` (SilkRoute #2877). route.py names those
    `ripped_open_uncounted` (older summaries: `ripped_open`, or the coverage
    gate's own `coverage_gate_nets`).
    """
    for key in ('ripped_open_uncounted', 'ripped_open', 'coverage_gate_nets'):
        if key in s:
            counted = set(s.get('failed_single') or []) | set(
                s.get('open_single') or [])
            return set(s.get(key) or []) - counted
    return set()


def _recount(merged: Dict, first: Dict, open_before: set,
             last: Optional[Dict] = None) -> None:
    """Re-derive `successful` / `failed` from the per-net state, in place.

    `successful` used to be last-wins like any other state key, so a reconciled
    run reported the LAST lap's recoveries as the run's routed count (SilkRoute
    #2805: `routed: 0` on a board with 22 nets routed -- the second lap
    recovered nothing). The failure lists ARE absolute (see merge_summaries),
    so the run's count is the first pass's plus every net it left open that
    nothing holds open at the end, minus every net it routed that something
    does -- which also counts the nets a reconciliation lap skips as "Already
    fully connected" (closed by the finalize or a casualty reconnect in
    between), which no lap's own `successful` includes.

    `failed` stays the last pass's (absolute) count, moved by whatever the
    nested folds changed after it -- plus the nets that pass holds open but
    leaves out of its own scoped count (`_uncounted_open`): without them a
    net a lap skipped "Already fully connected" and then broke was in
    neither `successful` nor `failed` (SilkRoute #2877: 19 + 12 of 32).
    """
    open_after = _failure_names(merged)
    if _is_int(first.get('successful')):
        f0 = _failure_names(first)
        r0 = set(first.get('routed_single') or [])
        merged['successful'] = (first['successful'] + len(f0 - open_after)
                                - len((open_after & r0) - f0))
    if _is_int(merged.get('failed')):
        extra = _uncounted_open(last) & open_before if last else set()
        merged['failed'] = max(0, merged['failed'] + len(extra)
                               + len(open_after - open_before)
                               - len(open_before - open_after))


def merge_summaries(summaries: List[Dict], aborted: bool = False) -> Optional[Dict]:
    """Reduce one-or-more summary dicts to a single tally.

    The run's PASSES -- the first pass and its reconciliation laps -- merge by
    `_merge_passes`. A `scope: "nested"` summary (a sub-run inside the plane
    finalize, SilkRoute #2805) is not a pass: it wins no state key, it adds its
    effort, and its per-net verdicts fold in where no later pass re-classified
    the net. Then `successful` / `failed` are recounted from the per-net state
    (`_recount`). A single summary, or an aborted reconciliation (pass 1
    wholesale, which is what is on disk), keeps its own counters.
    """
    if not summaries:
        return None
    passes = [s for s in summaries if s.get('scope') != NESTED_SCOPE]
    fold = bool(passes)
    if not fold:
        # Nothing but nested emissions (no outer pass printed): there is no
        # better word than theirs, so merge them as passes, as before #2805.
        passes = list(summaries)
    merged = _merge_passes(passes, aborted)
    for key in EFFORT_KEYS:
        merged[key] = sum(s.get(key, 0) for s in summaries)
    if aborted or len(summaries) == 1:
        return merged
    _rebuild_routed(merged, passes)
    open_before = _failure_names(merged)
    for i, s in enumerate(summaries):
        if fold and s.get('scope') == NESTED_SCOPE:
            later: set = set()
            for t in summaries[i + 1:]:
                if t.get('scope') != NESTED_SCOPE:
                    later |= _failure_names(t) | set(t.get('routed_single') or [])
            _fold_nested(merged, s, later)
    _recount(merged, passes[0], open_before, passes[-1])
    return merged


def _merge_passes(summaries: List[Dict], aborted: bool = False) -> Optional[Dict]:
    """Reduce the run's passes (no nested sub-runs) to a single tally.

    Per field class:

    * FAILURE STATE (failed_single / open_single / failed_multipoint /
      multipoint_pads_*) comes from the LAST summary, and is exact rather
      than a delta. Every net
      with a nonzero failure term is in the retry set by construction, and the
      sub-run re-derives each retried net's pad counts over ALL of that net's
      pads from the final-board union-find, so the last summary's numbers are
      absolute. Summing pad counts would double-count.
    * EFFORT is SUMMED: both passes are work this run cost the router, and an
      iteration tiebreak should see all of it. Taking effort from the last
      summary would make a badly failing candidate look cheap, since the
      reconciliation pass only re-routes a handful of nets.
    * The pad-pair keys are REBUILT, because they are whole-board in the first
      summary but reconcile-subset-scoped in the sub-run's.
    * Anything else is last-wins.

    `aborted` means the reconciliation raised AFTER printing its summary: it
    claims recoveries the board write may never have committed, so fall back to
    the first pass, which is what is definitely on disk.

    Degrades to the single-summary case unchanged. Returns None for an empty
    list.
    """
    if not summaries:
        return None
    merged = dict(summaries[0] if aborted else summaries[-1])

    for key in EFFORT_KEYS:
        merged[key] = sum(s.get(key, 0) for s in summaries)

    # INCOMPLETENESS IS STICKY. `complete: false` marks a run that did not
    # finish, and merging is last-wins for everything not named
    # above -- so a complete second pass would erase a partial first pass's
    # disclosure and the merged tally would read as a whole-board result built
    # partly on numbers nobody finished computing. Same reasoning as `aborted`
    # just below: what matters is what is definitely on disk. `.get(...,
    # True)` leaves an ordinary log untouched.
    if any(not s.get('complete', True) for s in summaries):
        merged['complete'] = False
        _p = next((s for s in summaries if not s.get('complete', True)), {})
        for k in ('status', 'stopped_in', 'deadline_s', 'elapsed_s'):
            if _p.get(k) is not None:
                merged[k] = _p[k]

    # THE ORACLE'S ANSWER IS STICKY IN THE OTHER DIRECTION. `oracle_check` is
    # not a last-wins field: the reconciliation sub-run never reaches the
    # oracle block, so it emits the initialiser `'skipped'`, and last-wins then
    # threw away a real answer from pass 1. Measured: a log carrying 10+
    # `ORACLE CHECK:` lines where KiCad contradicted in-process grading merged
    # to `oracle_check: 'skipped'` -- so the run's verdict rested on the
    # router's own tally while the summary said the authority had not been
    # consulted at all.
    #
    # Precedence, worst-news-first: a contradiction outranks agreement, which
    # outranks "could not ask", which outranks "did not ask".
    _ORACLE_RANK = {'failed': 4, 'ok': 3, 'unavailable': 2, 'disabled': 1}

    def _orank(v):
        return _ORACLE_RANK.get(str(v).split(' ')[0], 0)

    _oracles = [s.get('oracle_check') for s in summaries
                if s.get('oracle_check') is not None]
    if _oracles:
        merged['oracle_check'] = max(_oracles, key=_orank)

    # Rebuild the pad-pair tallies and the blockers key, which last-wins would
    # silently narrow to the reconcile subset (a 50/40 whole-board reading
    # becomes the sub-run's 3/2, or vanishes entirely). Skipped when aborted:
    # merged is already pass 1 wholesale, which is what is on disk.
    if len(summaries) > 1 and not aborted:
        first, last = summaries[0], summaries[-1]
        if 'pad_pairs_total' in first:
            if 'pad_pairs_total' in last:
                # Denominator: pass 1's whole board. Connected: that total minus
                # what is STILL open at end of run. A net the reconciliation
                # itself broke that pass 1 never graded subtracts its deficit
                # without widening the denominator -- conservative, same spirit
                # as the coverage-gate widening below.
                _deficit = sum(
                    e.get('pairs_total', 0) - e.get('pairs_connected', 0)
                    for e in (last.get('pad_pairs_open') or []))
                _total = first['pad_pairs_total']
                merged['pad_pairs_total'] = _total
                merged['pad_pairs_connected'] = max(0, _total - _deficit)
            else:
                # The sub-run printed a summary without pad-pair keys (its
                # emission is defensively try/except'd): pass 1's numbers are
                # the newest that exist.
                merged['pad_pairs_total'] = first['pad_pairs_total']
                merged['pad_pairs_connected'] = first.get('pad_pairs_connected', 0)
                if 'pad_pairs_open' in first:
                    merged['pad_pairs_open'] = first['pad_pairs_open']
        # `blockers` and `boxed_in` are both first-pass attribution: the
        # reconcile sub-run re-routes a SUBSET and its summary carries neither,
        # so without this a merged summary loses the evidence for nets that are
        # still failing. Filtered to the nets that ARE still failing, so a net
        # the reconcile fixed does not carry a stale accusation.
        _failed = None
        for _k in ('blockers', 'boxed_in'):
            if _k in first and _k not in merged:
                if _failed is None:
                    _failed = set(merged.get('failed_single') or [])
                    _failed |= {d.get('net_name') if isinstance(d, dict) else d
                                for d in (merged.get('failed_multipoint') or [])}
                merged[_k] = [e for e in first[_k] if e.get('net') in _failed]
        # `finalize_excluded_nets` carries WHOLE, not through the
        # still-failing filter: it is a list of net NAMES rather than per-net
        # records, and it states what the finalize declined to do BY PLAN --
        # something the reconcile sub-run neither repeats nor revokes. It is
        # stamped on the summary AFTER the JSON_SUMMARY line printed, so it
        # exists only on `first`; without this carry, last-wins drops it on
        # exactly the runs that reconciled -- i.e. the failing ones, where
        # telling "declined by plan" from "failed to" is the whole point.
        if ('finalize_excluded_nets' in first
                and 'finalize_excluded_nets' not in merged):
            merged['finalize_excluded_nets'] = first['finalize_excluded_nets']

    # DISTURBED-BUT-UNOWNED NETS ARE STICKY (#622 yw1: SA1 shipped with ZERO
    # copper, SA2/SA6 open, and the merged MIN said failed:2 deficit:0). A
    # middle pass's coverage_gate_nets / ripped_open_uncounted name rip
    # victims OUTSIDE that pass's --nets scope, verified broken against real
    # copper at emission time -- and a later, narrower sub-run's summary
    # carries neither key, so last-wins erased the only record of them.
    # Union them across all passes, dropping any net a LATER summary
    # CLASSIFIED (routed_single = recovered; failed/open/multipoint = that
    # pass took ownership and already counts it), so nothing double-counts.
    # terminal_restores merges the same way (per-net) so summary_min's
    # terminal_restores_broken survives the merge -- and a restore mark can
    # be superseded WITHIN its own pass: the reroute loop re-routes the
    # victim after the stub restore, and the pass-end routed_single
    # (re-derived from the final-board union-find) is the truth (yt1:
    # SDQ7/SDQ6/SA4 marked stub, same-pass routed, board grades clean; yv3:
    # single-summary form of the same). So a mark survives only while its
    # net is in neither its own pass's routed_single nor any later pass's
    # classification. This applies to SINGLE-summary logs too. When aborted,
    # only pass 1 (what is on disk) participates.
    _use = summaries[:1] if aborted else summaries

    def _classified_names(s):
        names = set(s.get('routed_single') or [])
        names |= set(s.get('failed_single') or [])
        names |= set(s.get('open_single') or [])
        names |= {d.get('net_name') if isinstance(d, dict) else d
                  for d in (s.get('failed_multipoint') or [])}
        return names

    _gate_all: List[str] = []
    _tr_merged: Dict = {}
    for _i, _s in enumerate(_use):
        _later: set = set()
        for _t in _use[_i + 1:]:
            _later |= _classified_names(_t)
        for _n in (list(_s.get('coverage_gate_nets') or [])
                   + list(_s.get('ripped_open_uncounted') or [])):
            if _n not in _later and _n not in _gate_all:
                _gate_all.append(_n)
        _own_routed = set(_s.get('routed_single') or [])
        for _n, _v in (_s.get('terminal_restores') or {}).items():
            if _v == 'full' or (_n not in _later
                                and _n not in _own_routed):
                _tr_merged[_n] = _v
    if _gate_all or 'coverage_gate_nets' in merged:
        merged['coverage_gate_nets'] = _gate_all
    if _tr_merged or 'terminal_restores' in merged:
        merged['terminal_restores'] = _tr_merged

    # Coverage-gate nets have NO routed result, so their pads never reach
    # multipoint_pads_total and a caller's
    # failures = len(failed_single) + pad-deficit weighs them ZERO, though they
    # ship at broken copper. Give each one weight 1, matching what failed_single
    # gives a net that produced no result at all, by widening the pad
    # denominator. They are in neither failed_single nor the pad tallies, so
    # this cannot double-count. It matters most on the LAST summary: those are
    # nets the reconciliation pass ITSELF broke through its rip escalation, and
    # without this a loop can read failures=0 on a board shipping disconnected
    # copper and stop.
    gate = merged.get('coverage_gate_nets') or []
    if gate:
        merged['multipoint_pads_total'] = (
            merged.get('multipoint_pads_total', 0) + len(gate))
    return merged


def merge_route_summaries(log: str) -> Optional[Dict]:
    """`merge_summaries` for a caller that only has the log text.

    Returns None when the log carries no summary at all.
    """
    raw = SUMMARY_RE.findall(log)
    if not raw:
        return None
    summaries = [json.loads(s) for s in raw]
    aborted = log.rfind(RECONCILE_ABORTED) > log.rfind(raw[-1])
    return merge_summaries(summaries, aborted)


def summary_min(merged: Dict, name_cap: int = 20) -> Dict:
    """The <1KB verdict an agent reads INSTEAD of the big summaries.

    Every value here is derived from the MERGED tally, so it carries the
    "run-scope plus recoveries" semantics automatically -- the trap the log
    warns about ("never scrape the LAST JSON_SUMMARY") cannot be re-imported
    through this line. Name lists are capped at `name_cap` with an explicit
    '+N more' marker, never silently truncated.

    `finalize_excluded_nets` (plane nets outside the route's --nets scope,
    excluded from the finalize by plan) is set on the summary AFTER the
    `JSON_SUMMARY:` line was printed, so it reaches `--json-out`, the dict
    `batch_route` returns, and this line -- not the printed big summary. It
    is included here only when present.

    Deliberately ABSENT: power_widths, ampacity, stacked copper --
    forensics that stay in the big summaries / --json-out. And the DRC-floor
    writeback verdict, which does not exist yet when this prints: the
    writeback runs afterwards and reports on its own, so a consumer must
    read both -- this line says nothing about whether the floors held.
    """
    def _names(vals) -> List[str]:
        names = [str(v) for v in (vals or [])]
        if len(names) > name_cap:
            return names[:name_cap] + [f'+{len(names) - name_cap} more']
        return names

    pairs = merged.get('pad_pairs_open') or []
    tr = merged.get('terminal_restores') or {}
    broken_restores = sorted(n for n, v in tr.items()
                             if v in ('full_open', 'stub'))
    total = merged.get('multipoint_pads_total') or 0
    conn = merged.get('multipoint_pads_connected') or 0
    out = {
        'scope': 'merged',
        'routed': merged.get('successful'),
        'failed': merged.get('failed'),
        'failed_single': _names(merged.get('failed_single')),
        'open_single': _names(merged.get('open_single')),
        'multipoint_deficit': max(0, total - conn),
        'pad_pairs_open': {
            'count': len(pairs),
            'nets': _names(sorted({p.get('net') for p in pairs
                                   if p.get('net')}))},
        'terminal_restores_broken': _names(broken_restores),
        'min_clearance_used': merged.get('min_clearance_used'),
        'vias': merged.get('total_vias'),
        # NOT wall clock, and named for what it actually counts. `total_time`
        # is the single-ended loop plus the reroute loop and nothing else --
        # phase-3 taps, rescues, the plane finalize, and parse/write all sit
        # outside it. Measured on splitflap_driver: 0.35 against 20.72 s of
        # real wall time, a 59x under-report. The big summary can afford to
        # call it `total_time` among thirty other keys; a one-line verdict an
        # agent reads INSTEAD of those cannot call it `duration_s` without
        # asserting the run took that long.
        'main_loop_time_s': merged.get('total_time'),
    }
    if merged.get('finalize_excluded_nets'):
        out['finalize_excluded_nets'] = _names(
            merged['finalize_excluded_nets'])
    return out


def _discard(path: str) -> None:
    """Best-effort unlink. A file we cannot remove is reported by the caller,
    never silently tolerated."""
    try:
        os.remove(path)
    except OSError:
        pass


def write_summary_file(path: str, merged: Optional[Dict]) -> None:
    """Publish `merged` at `path` ALL-OR-NOTHING. Raises if it cannot.

    `route.py --json-out` is a published contract with readers this repo does
    not own -- `place_route_loop --accept-cmd` hands the path straight to an
    arbitrary external judge -- and every reader opens it the same way:
    ``if os.path.isfile(js): json.load(...)``. So a file that EXISTS and does
    not parse is the worst artifact this can produce: the existence check
    passes and the parse raises, out of loops that catch only
    subprocess.TimeoutExpired.

    The call this replaced could not avoid producing exactly that. It was
    ``open(path, 'w')`` followed by ``json.dump(...)``: the open TRUNCATES the
    destination before the first chunk is encoded, and json.dump then streams
    -- it calls ``iterencode(o)`` with ``_one_shot=False``, so the C encoder is
    never used, with or without `indent`, and the pure-Python generator writes
    chunk by chunk straight into the handle. Any failure partway therefore
    published a valid PREFIX of the document. route.py's `except Exception`
    around the call cannot undo that: the truncation already happened, and it
    only prints a WARNING, after which route.py exits 0 like any other run.

    So: serialise FIRST (a payload that will not encode opens nothing at all),
    write to a sibling temp file, and publish with os.replace, which is atomic
    on POSIX and Windows alike. A reader sees the whole previous file or the
    whole new one, never half of either. Same idiom as board_store.put and the
    .kicad_pro writeback, and the one tests/stress/predictor_study.py adopted
    after a study run died on a JSONDecodeError that "read like a study failure
    and was a file-system race" -- this bug, in another file.

    Deliberately NO ``default=str``: route.py prints the same dict through a
    bare ``json.dumps`` outside any try, before this is ever reached, so an
    unserialisable summary is already a loud failure of the whole run.
    Coercing here would let the FILE carry a ``<obj at 0x...>`` repr that the
    stdout line refused -- non-deterministic, and silently divergent from
    ``merge_route_summaries(log)``, which a test compares against this file.

    Deliberately NO fallback document either. `converge.route_verdict` scores a
    truthy dict carrying none of the failure keys as `(0, 'clean')`, so an
    ``{'complete': false}`` placeholder would rank a broken candidate FIRST.
    Failing closed -- no file -- lands every caller in the `summary = {}` /
    "no summary" case they all already handle. Stated precisely, because the
    three handle it differently: compare_seeds ranks such a row last and never
    picks it as `best`; cmd_poses only annotates; place_portfolio DROPS it from
    the routed ranking and falls through to the static one, so with every probe
    unreadable it still names a best on crossings/HPWL alone (`probe_kind:
    null` is the only tell). That last one is pre-existing and is not made
    worse here -- but it is not "ranks last", and saying so would be the
    comfortable version.

    FAILING CLOSED MEANS DELETING THE DESTINATION, and that is not fussiness.
    An atomic publish that merely declines to overwrite leaves the PREVIOUS
    run's summary standing at `path` -- a complete, parseable document that
    every reader accepts as this run's, with no signal anywhere: the reader's
    guard sees valid JSON, so it reports no error, and the verdict is simply
    about the wrong run. That is worse than the truncated file this replaced,
    which at least announces itself. Measured: with os.replace forced to fail,
    a destination holding {"failed_single": ["OLD_RUN"]} still held it after a
    write of ["NEW_RUN"] -- and `place_route_loop` reuses
    `work/loop_round{N}_route.json` across runs and hands it to `--accept-cmd`,
    so the judge would score this round against the last one's tally.

    If the destination cannot be removed either -- the same lock that blocked
    the rename -- the stale file survives and the raised message SAYS SO, so
    the caller's warning is true rather than reassuring. Note the in-repo
    precedent at predictor_study.py:270 CATCHES this PermissionError instead.
    It can, because it then RE-READS the survivor and compares its argv_sha,
    raising SystemExit on disagreement -- it verifies rather than assumes.
    Nothing here can verify a route summary that way, so it re-raises.
    """
    tmp = f'{path}.{os.getpid()}.tmp'   # several routes can share a directory
    try:
        # indent=1, no sort_keys, default ensure_ascii: byte-identical to what
        # the streaming writer produced, so the on-disk format does not change.
        text = json.dumps({} if merged is None else merged, indent=1)
        with open(tmp, 'w', encoding='utf-8') as fh:
            fh.write(text)
        # Windows refuses os.replace while another process holds the
        # destination open (PermissionError: [WinError 5]).
        os.replace(tmp, path)
    except Exception as exc:
        _discard(tmp)
        _discard(path)
        stale = os.path.exists(path)
        raise OSError(
            f'could not publish {path}: {type(exc).__name__}: {exc}'
            + ('; a PREVIOUS run\'s summary is still there and could NOT be '
               'removed -- do not read it as this run\'s' if stale else
               '; no file was left behind')) from exc
