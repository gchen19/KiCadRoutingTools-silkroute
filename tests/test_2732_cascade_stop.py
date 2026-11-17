"""SilkRoute #2732: a stop requested INSIDE a Phase 3 rip-up cascade is taken.

#2566 made KICAD_STOP_FILE a cancel at Phase 3's net boundaries, but a net
already inside its rip-up cascade (rip a blocker, retry the tap, re-route the
victims, rip again for a victim...) ran the cascade to the end first -- NRST on
a TFBGA-216 board spent 198 s there, so a stop touched at the grace point was
overrun and the run killed with no board. The cascade frames now poll the stop
at every rung: a failed rung commits nothing, so a stop there restores what the
cascade ripped; a successful retry seen with the stop is dropped before its
victims re-route. Either way the board is back to its exact pre-cascade state
and the run goes straight to the WRITE.

esp_prog's Net-(C1-Pad1) enters a cascade in Phase 3 (rips /+3.3V, retries,
re-routes /+3.3V). The driver touches the stop file the moment the cascade's
first rip lands, and checks the copper at the cascade's exit against the
copper at its entry.

Run: .venv/bin/python -m pytest tests/test_2732_cascade_stop.py
"""
import os
import subprocess
import sys
import tempfile
import textwrap
import types

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(TESTS_DIR)
sys.path.insert(0, os.path.join(ROOT_DIR, 'py_router'))
sys.path.insert(0, os.path.join(ROOT_DIR, 'rust_router'))

import phase3_routing  # noqa: E402

_VENV_PY = os.path.join(ROOT_DIR, ".venv", "bin", "python")
PY = _VENV_PY if os.path.exists(_VENV_PY) else sys.executable
BOARD = os.path.join(ROOT_DIR, 'kicad_files', 'esp_prog.kicad_pcb')


def test_cascade_stop_reads_the_parked_cancel():
    state = types.SimpleNamespace()
    assert phase3_routing._cascade_stop(state) is False         # nothing parked
    state._phase3_cancel = None
    assert phase3_routing._cascade_stop(state) is False
    flag = []
    state._phase3_cancel = lambda: bool(flag)
    assert phase3_routing._cascade_stop(state) is False
    flag.append(1)
    assert phase3_routing._cascade_stop(state) is True


#: route.py's __main__ with try_phase3_ripup wrapped: the first cascade
#: touches the stop file as soon as its first rip lands, and on exit reports
#: (a) whether every segment/via on the board at the cascade's entry is still
#: there and (b) how long the cascade ran after the stop.
_DRIVER = textwrap.dedent('''
    import os, runpy, sys, time
    sys.path.insert(0, os.path.join(sys.argv[1], "py_router"))
    sys.path.insert(0, os.path.join(sys.argv[1], "rust_router"))
    import phase3_routing as p3
    STOP = os.environ["KICAD_STOP_FILE"]
    _orig_cascade, _orig_rip = p3.try_phase3_ripup, p3.rip_up_net
    done = []

    def _sig(pcb):
        segs = {(round(s.start_x, 4), round(s.start_y, 4), round(s.end_x, 4),
                 round(s.end_y, 4), s.layer, s.net_id) for s in pcb.segments}
        vias = {(round(v.x, 4), round(v.y, 4), v.net_id) for v in pcb.vias}
        return segs, vias

    def _rip(*a, **k):
        out = _orig_rip(*a, **k)
        if out[0] is not None and not os.path.exists(STOP):
            open(STOP, "w").close()
            done.append(time.monotonic())
            print("TEST: stop touched after the cascade's first rip", flush=True)
        return out

    def _cascade(net_id, completed_result, failed_edge_blocking, lm_segments,
                 lm_vias, pcb_data, *a, **k):
        if done:
            return _orig_cascade(net_id, completed_result, failed_edge_blocking,
                                 lm_segments, lm_vias, pcb_data, *a, **k)
        before = _sig(pcb_data)
        p3.rip_up_net = _rip
        try:
            res = _orig_cascade(net_id, completed_result, failed_edge_blocking,
                                lm_segments, lm_vias, pcb_data, *a, **k)
        finally:
            p3.rip_up_net = _orig_rip
        if done:
            after = _sig(pcb_data)
            lost = len(before[0] - after[0]) + len(before[1] - after[1])
            print(f"TEST: cascade ran {time.monotonic() - done[0]:.3f}s after the stop; "
                  f"pre-cascade copper lost={lost}; retry kept={res is not None}",
                  flush=True)
        return res

    p3.try_phase3_ripup = _cascade
    sys.argv = [os.path.join(sys.argv[1], "py_router", "route.py")] + sys.argv[2:]
    runpy.run_path(sys.argv[0], run_name="__main__")
''')


def test_a_stop_inside_a_rip_up_cascade_restores_the_board_and_writes():
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, 'out.kicad_pcb')
        env = dict(os.environ, KICAD_STOP_FILE=os.path.join(td, 'stop'),
                   PYTHONUNBUFFERED='1')
        r = subprocess.run(
            [PY, '-c', _DRIVER, ROOT_DIR, BOARD, '--output', out,
             '--nets', '*', '--escalation', 'off'],
            cwd=ROOT_DIR, env=env, capture_output=True, text=True, timeout=600)
        log = r.stdout + r.stderr
        assert r.returncode == 0, log[-3000:]
        assert 'TEST: stop touched after the cascade' in log, log[-3000:]
        # the cascade saw the stop and bailed before its victims re-routed
        assert "rip-up cascade: dropping the N=1 retry" in log, log[-3000:]
        tail = log.split('TEST: stop touched', 1)[1]
        assert 'Re-routing 1 ripped net(s)' not in tail.split('TEST: cascade ran')[0]
        assert 'pre-cascade copper lost=0; retry kept=False' in log, log[-3000:]
        # ...and the run went on to the WRITE (Phase 3 cancelled at the next net)
        assert 'Phase 3 cancelled by user' in tail, log[-3000:]
        assert 'CHECKPOINT STOP (KICAD_STOP_FILE)' in tail, log[-3000:]
        assert os.path.exists(out), log[-3000:]
        with open(out) as f:
            assert f.read().count('(segment') > 0


if __name__ == '__main__':
    import pytest
    sys.exit(pytest.main([__file__, '-q']))
