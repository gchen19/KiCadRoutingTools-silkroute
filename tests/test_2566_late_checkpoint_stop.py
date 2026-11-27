"""SilkRoute #2566: KICAD_STOP_FILE is honoured AFTER the single-ended loop.

The single-ended loop polled the stop file between nets and nothing after it
did, and the board is written only at the end of the run. On a TFBGA-216
board (64 nets) the main pass had routed 56 nets when a 900 s budget ran out
inside the multi-point taps; the caller's only option was a kill, and the
kill threw the routed copper away. Now every later phase boundary (reroute
loop, Phase 3, #134 recovery, rescue, terminal escalation, cleanup) checks
the file, and Phase 3 / the casualty reconcile / the rescue / the terminal
escalation take it as a cancel at their net boundaries -- so a stop touched
late still ends in the WRITE, with the board as it stood.

Run: .venv/bin/python -m pytest tests/test_2566_late_checkpoint_stop.py
"""
import os
import subprocess
import sys
import tempfile
import textwrap

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(TESTS_DIR)
sys.path.insert(0, os.path.join(ROOT_DIR, 'py_router'))
sys.path.insert(0, os.path.join(ROOT_DIR, 'rust_router'))

import env_knobs  # noqa: E402
import route  # noqa: E402

_VENV_PY = os.path.join(ROOT_DIR, ".venv", "bin", "python")
PY = _VENV_PY if os.path.exists(_VENV_PY) else sys.executable
BOARD = os.path.join(ROOT_DIR, 'kicad_files', 'cap_chain.kicad_pcb')


def test_late_stop_is_false_without_a_stop_file(monkeypatch, tmp_path):
    monkeypatch.setattr(env_knobs, 'STOP_FILE', None)
    assert route.late_checkpoint_stop(False, 'x') is False
    assert route.late_checkpoint_stop(True, 'x') is True
    sentinel = object()
    assert route.stop_aware_cancel(sentinel) is sentinel     # unchanged


def test_late_stop_reads_the_file_at_call_time(monkeypatch, tmp_path, capsys):
    stop = tmp_path / 'stop'
    monkeypatch.setattr(env_knobs, 'STOP_FILE', str(stop))
    cancel = route.stop_aware_cancel(None)
    assert route.late_checkpoint_stop(False, 'the multi-point taps') is False
    assert cancel() is False
    stop.write_text('')
    assert cancel() is True
    assert route.late_checkpoint_stop(False, 'the multi-point taps') is True
    assert 'exists before the multi-point taps' in capsys.readouterr().out
    # a caller's own cancel still counts
    stop.unlink()
    assert route.stop_aware_cancel(lambda: True)() is True


#: Runs route.py's __main__ with the stop file created the moment the
#: single-ended loop's results are synced (just before Phase 3) -- i.e. a
#: stop touched AFTER the last net of the main pass, which the old code
#: never read.
_DRIVER = textwrap.dedent('''
    import os, runpy, sys
    sys.path.insert(0, os.path.join(sys.argv[1], "py_router"))
    sys.path.insert(0, os.path.join(sys.argv[1], "rust_router"))
    import routing_common
    _orig = routing_common.sync_pcb_data_segments
    def _sync(*a, **k):
        open(os.environ["KICAD_STOP_FILE"], "w").close()
        return _orig(*a, **k)
    routing_common.sync_pcb_data_segments = _sync
    sys.argv = [os.path.join(sys.argv[1], "py_router", "route.py")] + sys.argv[2:]
    runpy.run_path(sys.argv[0], run_name="__main__")
''')


def test_a_stop_after_the_main_pass_still_writes_the_board():
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, 'out.kicad_pcb')
        stop = os.path.join(td, 'stop')
        env = dict(os.environ, KICAD_STOP_FILE=stop, PYTHONUNBUFFERED='1')
        r = subprocess.run(
            [PY, '-c', _DRIVER, ROOT_DIR, BOARD, '--output', out,
             '--nets', '*', '--escalation', 'off'],
            cwd=ROOT_DIR, env=env, capture_output=True, text=True, timeout=600)
        log = r.stdout + r.stderr
        assert r.returncode == 0, log[-3000:]
        assert os.path.exists(stop)
        assert 'CHECKPOINT STOP (KICAD_STOP_FILE)' in log, log[-3000:]
        assert 'before the multi-point taps (Phase 3)' in log, log[-3000:]
        assert 'Multi-point Phase 3' not in log
        assert os.path.exists(out), log[-3000:]
        with open(out) as f:
            assert f.read().count('(segment') > 0      # the main pass's copper


#: A stop that lands INSIDE the plane finalize (SilkRoute #2566 follow-up:
#: TFBGA-216 was in repair_planes' GND pad repair when the stop came, and the
#: finalize polled nothing, so the caller had to kill the run at its
#: deadline). The fill-aware pre-gate is forced to report the pour net broken
#: so the engine leg runs on this small board, and the stop file is touched
#: as repair_planes starts.
_FINALIZE_DRIVER = textwrap.dedent('''
    import os, runpy, sys
    sys.path.insert(0, os.path.join(sys.argv[1], "py_router"))
    sys.path.insert(0, os.path.join(sys.argv[1], "rust_router"))
    import check_connected, repair_planes
    _orig = repair_planes.repair_planes
    def _rp(*a, **k):
        open(os.environ["KICAD_STOP_FILE"], "w").close()
        return _orig(*a, **k)
    repair_planes.repair_planes = _rp
    check_connected.check_net_connectivity = (
        lambda *a, **k: {"connected": False})
    sys.argv = [os.path.join(sys.argv[1], "py_router", "route.py")] + sys.argv[2:]
    runpy.run_path(sys.argv[0], run_name="__main__")
''')
GND_BOARD = os.path.join(ROOT_DIR, 'kicad_files',
                         'lvds_converter_dualclk_gnd.kicad_pcb')


def test_a_stop_inside_the_plane_finalize_skips_its_later_legs():
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, 'out.kicad_pcb')
        stop = os.path.join(td, 'stop')
        env = dict(os.environ, KICAD_STOP_FILE=stop, PYTHONUNBUFFERED='1')
        r = subprocess.run(
            [PY, '-c', _FINALIZE_DRIVER, ROOT_DIR, GND_BOARD, '--output', out,
             '--nets', '*', '--escalation', 'off'],
            cwd=ROOT_DIR, env=env, capture_output=True, text=True, timeout=600)
        log = r.stdout + r.stderr
        assert r.returncode == 0, log[-3000:]
        assert 'Plane finalize (#562): repairing' in log, log[-3000:]
        assert 'Plane repair cancelled' in log, log[-3000:]
        # Callers (SilkRoute's krt_run) read the FIRST checkpoint line; a
        # bare "exists;" from a nested sub-run reads as a main-pass stop.
        first = next(l for l in log.splitlines()
                     if 'CHECKPOINT STOP (KICAD_STOP_FILE)' in l)
        assert 'exists before the plane finalize' in first, first
        assert '[finalize timing] oracle leg' not in log
        assert 'Final reconciliation: retrying' not in log
        assert os.path.exists(out), log[-3000:]


if __name__ == '__main__':
    import pytest
    sys.exit(pytest.main([__file__, '-q']))
