"""`pysdrlib info`: what this installation is and whether it is ready to use

    pysdrlib info           # the version and where it is, the extensions, each driver's library, udev, images,
                            # the radios attached and those that didn't answer, the optional packages, the environment
    pysdrlib info --json    # the same, as JSON

Nothing is measured (`pysdrlib bench` does that), nothing is written and no radio is opened. Each thing that is not
ready ends its line with the command that fixes it, and those are gathered at the end under "To do".

A program built on pysdrlib can put the same in its own report: `info()` is the dict, `todo(d)` what isn't ready and
the command for each, `text(d)` the lines `pysdrlib info` prints.
"""
import importlib.machinery
import os
import platform
import sys
import warnings
from pathlib import Path

from . import _env

PACKAGE = Path(__file__).resolve().parent


def cpu():
    """The CPU's model name (as the platform gives it)"""
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.lower().startswith(("model name", "hardware", "cpu model")):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or platform.machine()


def _checkout() -> bool:
    """pysdrlib runs from a source checkout (its C++ next to it), not an installed package"""
    return (PACKAGE.parents[1] / "csrc" / "pysdrlib_native").is_dir()


def installation():
    from . import __version__
    return {"version": __version__, "path": str(PACKAGE), "kind": "source checkout" if _checkout() else "installed",
            "python": f"{platform.python_implementation()} {platform.python_version()}", "platform": platform.platform(),
            "cpu": cpu(), "cpus": os.cpu_count(), "simd": _simd()}


def _simd():
    """{"level": the build of the conversion's loops running ("avx2", "generic"), "cpu": what the CPU has} (None: the
    extension isn't built)"""
    try:
        from .base.lib import samples
    except ImportError:
        return None
    return {"level": samples.simd(), "cpu": samples.cpu()}


def extensions():
    """{package: compiled for this Python} of each compiled extension (base: the sample conversions every driver uses)"""
    suffixes = tuple(importlib.machinery.EXTENSION_SUFFIXES)
    out = {}
    for lib in sorted(PACKAGE.glob("*/lib")):
        if not (lib / "__init__.py").is_file():
            continue
        out[lib.parent.name] = any(p.name.endswith(suffixes) and p.name.startswith("_") for p in lib.iterdir())
    return out


def libraries():
    """{driver: {"library", "kind" (bundled, cached, stale, system) or None, "path", "note"}}"""
    from ._ext import build
    out = {}
    for driver, lib in build.libraries().items():
        try:
            have = lib.locate()
        except Exception as e:   # (asking the system failed: say so, don't stop)
            have = ("error", f"{type(e).__name__}: {e}")
        out[driver] = {"library": lib.name, "kind": have[0] if have else None, "path": str(have[1]) if have else None,
                       "note": lib.note}
    return out


def udev():
    """{"needed": on Linux, "file", "installed"}"""
    from . import udev as rules
    linux = sys.platform.startswith("linux")
    return {"needed": linux, "file": str(rules.RULES_FILE), "installed": linux and rules.RULES_FILE.is_file()}


def images():
    """{family: {"have": cached images, "of": all of them}}"""
    from . import images as imgs
    out = {}
    for family in ("uhd", "bladerf"):
        names = imgs.group(family)
        out[family] = {"have": sum(imgs.have(n) for n in names), "of": len(names)}
    return out


def radios():
    """{"attached": [{driver, serial, label}], "unanswered": devices.unanswered(), "unbuilt": drivers not looked for,
    "warnings": what finding them warned, but for stale libraries (`libraries` has those)}. Opens no radio, probes no
    network"""
    from . import devices
    from ._ext.utils import StaleLibrary, no_build
    with warnings.catch_warnings(record=True) as warned, no_build():   # (a report builds nothing, PYSDRLIB_BUILD=auto or not)
        warnings.simplefilter("default")
        found = devices.find()
        silent = devices.unanswered(found)
    return {"attached": [{"driver": i.driver, "serial": i.serial, "label": i.label} for i in found],
            "unanswered": silent, "unbuilt": devices.unbuilt(),
            "warnings": list(dict.fromkeys(str(w.message) for w in warned if not issubclass(w.category, StaleLibrary)))}


def optional():
    """{package: its version, or None if it isn't installed} of the packages some features need"""
    from importlib import metadata
    out = {}
    for name in ("pyzmq", "zeroconf"):
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            out[name] = None
    return out


def info():
    """{"pysdrlib", "extensions", "libraries", "udev", "images", "radios", "optional", "environment", "todo"}: plain
    values; "todo" is [(what is not ready, the command that fixes it)]"""
    d = {"pysdrlib": installation(), "extensions": extensions(), "libraries": libraries(), "udev": udev(),
         "images": images(), "radios": radios(), "optional": optional(), "environment": _env.set_variables()}
    d["todo"] = todo(d)
    return d


def todo(d) -> list:
    """[(what is not ready, the command that fixes it)] in `info()`'s dict"""
    out = []
    missing = [n for n, built in d["extensions"].items() if not built]
    if missing:
        fix = "python tools/builder.py -c" if d["pysdrlib"]["kind"] == "source checkout" else "pip install --force-reinstall pysdrlib"
        out.append((f"extensions not compiled for this Python: {', '.join(missing)}", fix))
    lacking = [n for n, lib in d["libraries"].items() if lib["kind"] is None]
    if lacking:
        out.append((f"vendor library missing: {', '.join(lacking)}", f"pysdrlib build {' '.join(lacking)}"))
    stale = [n for n, lib in d["libraries"].items() if lib["kind"] == "stale"]
    if stale:
        out.append((f"vendor library built from older sources: {', '.join(stale)}", "pysdrlib build --all"))
    if d["udev"]["needed"] and not d["udev"]["installed"]:
        out.append(("no udev rules: USB radios open only as root", 'sudo "$(command -v pysdrlib)" udev --install'))
    for u in d["radios"]["unanswered"]:
        out.append((f"{u['what']} on USB {u['path']} ({u['driver']})", u["reason"]))
    if d["optional"].get("pyzmq") is None:
        out.append(("no pyzmq: servers, clients and relays need it", "pip install 'pysdrlib[remote]'"))
    return out


def _library_line(driver, lib, width):
    kind = lib["kind"]
    if kind is None:
        where = f"missing: `pysdrlib build {driver}`" + (f" ({lib['note']})" if lib["note"] else "")
    elif kind == "stale":
        where = f"stale (built from older sources): `pysdrlib build --all`"
    else:
        where = f"{kind}: {lib['path']}"
    return f"  {driver:<{width}}  {lib['library']:<10} {where}"


def text(d) -> list:
    """The lines `pysdrlib info` prints for `info()`"""
    p, r = d["pysdrlib"], d["radios"]
    out = [f"pysdrlib {p['version']} ({p['kind']}): {p['path']}",
           f"  {p['python']} on {p['platform']}", f"  CPU: {p['cpu']}, {p['cpus']} logical CPUs"
           + (f"; conversions: {p['simd']['level']}" if p.get("simd") else "")]
    built = [n for n, ok in d["extensions"].items() if ok]
    missing = [n for n, ok in d["extensions"].items() if not ok]
    out.append("Extensions: " + (", ".join(built) or "none") + (f"; not compiled: {', '.join(missing)}" if missing else ""))
    out.append("Vendor libraries:")
    width = max(map(len, d["libraries"]), default=0)
    out += [_library_line(n, lib, width) for n, lib in d["libraries"].items()]
    u = d["udev"]
    if u["needed"]:
        out.append(f"udev rules: {u['file'] if u['installed'] else 'not installed (USB radios open only as root)'}")
    out.append("Images: " + ", ".join(f"{f} {i['have']}/{i['of']} cached" for f, i in d["images"].items())
               + " (`pysdrlib images` fetches what the attached radios need)")
    if r["attached"]:
        out.append("Radios:")
        out += [f"  {a['driver']}  {a['serial'] or '-'}  {a['label']}" for a in r["attached"]]
    else:
        out.append("Radios: none found (`pysdrlib.open(\"sim\")` needs no hardware)")
    if r["unanswered"]:
        out.append("On USB, not usable:")
        out += [f"  {x['driver']}  {x['serial'] or '-'}  {x['path']}: {x['reason']}" for x in r["unanswered"]]
    out += [f"  warning: {w}" for w in r["warnings"]]
    out.append("Optional: " + ", ".join(f"{n} {v}" if v else f"{n} not installed" for n, v in d["optional"].items()))
    if d["environment"]:
        out.append("Environment: " + ", ".join(f"{k}={v}" for k, v in d["environment"].items()))
    if d["todo"]:
        out.append("To do:")
        out += [f"  {what}: {fix}" for what, fix in d["todo"]]
    else:
        out.append("Ready.")
    return out


def add_arguments(sub):
    """Add the `info` command to the `pysdrlib` command's subparsers"""
    p = sub.add_parser("info", help="this installation: version, extensions, libraries, udev, images, radios, environment",
                       description=__doc__.split("\n\n")[0])
    p.add_argument("--json", action="store_true", help="as JSON")


def run(args) -> int:
    """`pysdrlib info`: 0"""
    d = info()
    if args.json:
        import json
        print(json.dumps(d, indent=2, default=str))
    else:
        print("\n".join(text(d)))
    return 0
