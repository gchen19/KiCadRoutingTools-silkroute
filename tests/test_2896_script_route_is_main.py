"""Run as a script, route.py is ONE module: `import route` returns `__main__` (SilkRoute #2896).

Run as a script, route.py is `__main__`. Mid-routing it is then imported
again under the name `route` -- repair_planes' `from route import
_dump_engine_config` / `from route import batch_route`, and route_planes'
top-level `from route import _dump_engine_config` via plane_pad_tap -- which
used to load a SECOND copy of the module with its own globals and its own
function attributes. #2805 was that divergence (fixed by moving the state into
route_summary); the #2855 audit found nothing left that differs today, but the
next module global or `batch_route.<attr>` would split again. route.py now
aliases `sys.modules['route']` to `__main__` at its script entry, so the CLI
uses one module object, as the GUI (which imports `route` once) always did.

The driver runs route.py as `__main__` (runpy, the same entry `python
py_router/route.py` takes) on lvds_converter_dualclk, whose GND pour pads are
tapped mid-routing: plane_pad_tap.try_tap_pad -> route_planes -> `from route
import _dump_engine_config` (the path the #2855 audit named). It records, at
that moment, whether `sys.modules['route']` is the running `__main__`.

Run: .venv/bin/python -m pytest tests/test_2896_script_route_is_main.py
"""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(TESTS_DIR)
_VENV_PY = os.path.join(ROOT_DIR, ".venv", "bin", "python")
PY = _VENV_PY if os.path.exists(_VENV_PY) else sys.executable
BOARD = os.path.join(ROOT_DIR, 'kicad_files', 'lvds_converter_dualclk.kicad_pcb')

#: Wraps plane_pad_tap.try_tap_pad -- whose lazy `from route_planes import`
#: runs route_planes' top-level `from route import _dump_engine_config` -- and,
#: after each call, records whether the `route` module in sys.modules is the
#: running __main__. An audit hook counts every FRESH load of a module named
#: `route` (a cached import raises no 'import' event): a second copy is one.
_DRIVER = textwrap.dedent('''
    import json, os, runpy, sys
    root, report, script = sys.argv[1], sys.argv[2], sys.argv[3]
    sys.path.insert(0, os.path.join(root, "py_router"))
    sys.path.insert(0, os.path.join(root, "rust_router"))
    fresh = []
    sys.addaudithook(lambda ev, args: fresh.append(1)
                     if ev == "import" and args[0] == "route" else None)
    import plane_pad_tap as ppt
    _orig = ppt.try_tap_pad
    seen = []

    def _probe(*a, **k):
        out = _orig(*a, **k)
        main = sys.modules["__main__"]
        mod = sys.modules.get("route")
        seen.append({
            "route_loaded": mod is not None,
            "same_module": mod is main,
            "same_batch_route": (mod is not None and
                                 getattr(mod, "batch_route", None)
                                 is main.__dict__.get("batch_route")),
            "fresh_route_loads": len(fresh),
        })
        with open(report, "w") as fh:
            json.dump(seen, fh)
        return out

    ppt.try_tap_pad = _probe
    sys.argv = [script] + sys.argv[4:]
    runpy.run_path(script, run_name="__main__")
''')


class TestScriptRouteIsMain(unittest.TestCase):
    def test_mid_route_import_is_the_running_main_not_a_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            driver = os.path.join(tmp, 'driver.py')
            with open(driver, 'w') as fh:
                fh.write(_DRIVER)
            report = os.path.join(tmp, 'report.json')
            out = os.path.join(tmp, 'out.kicad_pcb')
            script = os.path.join(ROOT_DIR, 'py_router', 'route.py')
            proc = subprocess.run(
                [PY, driver, ROOT_DIR, report, script, BOARD, out],
                cwd=ROOT_DIR, capture_output=True, text=True, timeout=600,
                stdin=subprocess.DEVNULL, check=False)
            tail = proc.stdout[-3000:] + proc.stderr[-3000:]
            self.assertTrue(os.path.exists(report),
                            'no plane-pad tap ran (route never imported):\n' + tail)
            with open(report) as fh:
                seen = json.load(fh)
        self.assertTrue(seen, tail)
        for rec in seen:
            self.assertTrue(rec['route_loaded'], rec)
            self.assertTrue(rec['same_module'],
                            "the mid-route `import route` loaded a second "
                            "copy of route.py beside __main__: %r" % rec)
            self.assertTrue(rec['same_batch_route'], rec)
            self.assertEqual(rec['fresh_route_loads'], 0, rec)

    def test_alias_is_script_only_and_before_any_import(self):
        # Imported (the GUI), route.py must not touch sys.modules['route'];
        # the alias must precede every import so a module route.py imports
        # that itself imports `route` already sees __main__.
        with open(os.path.join(ROOT_DIR, 'py_router', 'route.py')) as fh:
            src = fh.read()
        head = src.split('\nimport env_knobs', 1)[0]
        self.assertIn('if __name__ == "__main__":', head)
        self.assertIn('setdefault("route"', head)


if __name__ == '__main__':
    unittest.main()
