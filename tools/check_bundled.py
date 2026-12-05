#!/usr/bin/env python
"""Check an installed wheel: every driver's library is the bundled copy, loads, and resolves every symbol its
extension needs. Run it with the wheel installed, on a host with no vendor packages (CI, cibuildwheel):

    python tools/check_bundled.py
"""
import os
import subprocess
import sys

ONE = """
import importlib, sys
from pysdrlib._ext import build
driver = sys.argv[1]
kind = build.libraries()[driver].locate()[0]
assert kind == "bundled", f"{driver}: the library is {kind}, not bundled"
importlib.import_module(f"pysdrlib.{driver}.lib")
"""

def main() -> int:
    if not sys.platform.startswith(("linux", "win32")):
        print("no bundled libraries on this platform")
        return 0
    from pysdrlib._ext import build
    drivers = list(build.libraries())
    if sys.platform == "win32":
        drivers.remove("extio")   # not ported (see tools/bundle.py)
    failed = 0
    for driver in drivers:
        # its own process, and every symbol bound at load: one left out fails here, not at the first call
        done = subprocess.run([sys.executable, "-I", "-c", ONE, driver], env={**os.environ, "LD_BIND_NOW": "1"})
        print(f"{driver}: {'ok' if not done.returncode else 'FAILED'}", flush=True)
        failed += bool(done.returncode)
    return 1 if failed else 0

if __name__ == "__main__":
    sys.exit(main())
