"""`pysdrlib build`: build the vendor libraries a driver needs, and in a source checkout pysdrlib's own extensions

    pysdrlib build                  # which drivers have their library, and which need one built
    pysdrlib build uhd              # build UHD's (a few minutes)
    pysdrlib build --all            # every library that is missing, or stale (built from older sources)
    pysdrlib build uhd --force      # build it again, even where one is installed or built before

Drivers need their vendor's library (libhackrf, libuhd...). A Linux wheel carries them all ("bundled"), so there is
nothing to do; `--force` builds your own, which then takes the bundled one's place, and `PYSDRLIB_SYSTEM_LIBS` loads the
installed one instead ("1", or names such as "uhd,hackrf"). An install from source has none bundled: use the one you
installed, or build the copy that comes with pysdrlib: it is built out of the source tree with cmake into a cache, and nothing is installed system-wide. Importing
a driver never builds anything by itself (UHD alone takes minutes): it says to run this. `PYSDRLIB_BUILD=auto` in the
environment restores building on first use.

The cache is `_ext/cache` inside the installed package where that can be written (a virtual environment, a checkout),
else the per-user cache (`~/.cache/pysdrlib`, `%LOCALAPPDATA%\\pysdrlib`). `PYSDRLIB_CACHE=DIR` in the environment makes DIR
the cache: it is built into and looked in first. A copy built from the current sources is preferred to an older one.

In a source checkout (`csrc/` next to `src/`) every `pysdrlib build` first compiles pysdrlib's own C++ extensions in
place, for the Python that runs it: the sample conversion every device uses (`base`) and each driver's. Only those whose
sources changed are compiled again (`--force`: all of them). An installed package has them compiled already.

A build compiles one file per processor at once, or fewer if the available memory has no room for that many (1 GiB each).
`CMAKE_BUILD_PARALLEL_LEVEL=N` in the environment sets the number instead.
"""
import importlib
import importlib.util
import subprocess
import sys
import time
from pathlib import Path


NOT_DRIVERS = ("__init__", "utils", "settings", "build", "stubs")


def libraries() -> dict:
    """{driver name: its utils.VendorLibrary} for every driver with a vendor library to find or build"""
    found = {}
    for path in sorted(Path(__file__).parent.glob("*.py")):
        if path.stem in NOT_DRIVERS:
            continue
        lib = getattr(importlib.import_module(f"pysdrlib._ext.{path.stem}"), "LIB", None)
        if lib is not None:
            found[path.stem] = lib
    return found


def source_checkout():
    """The repository this copy of pysdrlib is in, if it has the C++ sources to compile; None for an installed package"""
    root = Path(__file__).resolve().parents[3]
    return root if (root / "setup.py").is_file() and (root / "csrc" / "pysdrlib_native").is_dir() else None


def compile_extensions(root, force=False) -> bool:
    """Compile pysdrlib's own extensions in place, in the checkout at `root`; False if it failed. (The compiler's output
    goes to stderr: stdout is the command's)"""
    needed = {"setuptools": "setuptools>=77", "numpy": "numpy", "pybind11": "pybind11>=2.13"}   # no build isolation here
    missing = [requirement for module, requirement in needed.items() if importlib.util.find_spec(module) is None]
    if missing and subprocess.run([sys.executable, "-m", "pip", "install", *missing], stdout=2).returncode:
        return False
    print("pysdrlib: compiling the extensions (csrc/) ...", file=sys.stderr, flush=True)
    command = [sys.executable, "setup.py", "-q", "build_ext", "-i", *(["-f"] if force else [])]
    return subprocess.run(command, cwd=root, stdout=2).returncode == 0


def add_arguments(sub):
    """Add the `build` command to the `pysdrlib` command's subparsers"""
    parser = sub.add_parser("build", help="build the vendor libraries drivers need (and, in a checkout, the extensions)",
                            description=__doc__.split("\n\n")[0])
    parser.add_argument("drivers", nargs="*", metavar="DRIVER", help="drivers to build the library of (none: show where each stands)")
    parser.add_argument("--all", action="store_true", help="build every library that is missing or stale")
    parser.add_argument("--force", action="store_true", help="build even if the library is installed or was built before")
    return parser


def run(args) -> int:
    """`pysdrlib build`: returns the exit status"""
    libs = libraries()
    unknown = [d for d in args.drivers if d not in libs]
    if unknown:
        print(f"error: no driver {', '.join(map(repr, unknown))} with a library to build (have: {', '.join(libs)})", file=sys.stderr)
        return 2
    root = source_checkout()
    if root and not compile_extensions(root, args.force):
        print("error: the extensions did not compile", file=sys.stderr)
        return 1
    targets = list(libs) if args.all else args.drivers
    if not targets:
        return status(libs)
    failed = built = 0
    for driver in targets:
        lib = libs[driver]
        have = lib.locate()
        if have and have[0] != "stale" and not args.force:
            print(f"{driver}: already available ({have[0]}: {have[1]})")
            continue
        print(f"{driver}: building {lib.name}" + (f" ({lib.note})" if lib.note else "") + " ...", flush=True)
        started = time.monotonic()
        try:
            path = lib.build()
        except RuntimeError as exc:
            print(f"{driver}: {exc}", file=sys.stderr)
            failed += 1
            continue
        print(f"{driver}: built {path} in {time.monotonic() - started:.0f} s")
        built += 1
        if have and have[0] == "system":
            print(f"{driver}: (the installed {have[1]} is still the one that gets loaded)")
    if failed:
        return 1
    if built:   # (where things stand now, in a process that loads what was built)
        print(flush=True)
        subprocess.run([sys.executable, "-m", "pysdrlib", "info"])
    return 0


def status(libs) -> int:
    """Print where each driver's library is; 0"""
    width = max(map(len, libs))
    for driver, lib in libs.items():
        have = lib.locate()
        where = f"{have[0]}: {have[1]}" + (" (built from older sources: run `pysdrlib build --all`)" if have and have[0] == "stale" else "") if have else f"missing: run `pysdrlib build {driver}`" + (f" ({lib.note})" if lib.note else "")
        print(f"{driver:<{width}}  {lib.name:<10} {where}")
    return 0
