"""Build and load helpers for the UHD (USRP) extension.

The extension uses UHD's C API and is compiled WITHOUT linking libuhd (only the vendored uhd.h is needed), so
packaging never builds or needs the library and wheels build anywhere. libuhd is found or built on the user's
machine when `pysdrlib build uhd` is run (or, with PYSDRLIB_BUILD=auto, the first time
`pysdrlib.uhd` is imported); see `utils.VendorLibrary`. The bundled copy is a trimmed snapshot of
UHD's sources (see tools/vendor.py), built for the B2xx family, the X300/X310 and the X410. Building it takes a minute or
more and needs cmake, a C++17 compiler, Boost and libusb; it needs no network and no Python.
"""
from pathlib import Path

from . import utils

VENDOR = Path("src/pysdrlib/uhd/vendor")   # relative to the repository root, for setup.py

USB_VENDOR = "2500"   # Ettus Research
# USB radios `pysdrlib udev` writes rules for: (what it is, vendor id, product id pattern or None for all)
UDEV = (("Ettus USRP B2xx", USB_VENDOR, None),)

# The Boost libraries a Windows wheel's build needs (vcpkg's boost-<name>)
BOOST = (
    "algorithm", "asio", "assign", "bind", "chrono", "circular-buffer", "container", "crc", "date-time", "dll",
    "dynamic-bitset", "endian", "filesystem", "format", "function", "graph", "heap", "icl", "interprocess",
    "lexical-cast", "lockfree", "math", "numeric-conversion", "optional", "property-tree", "serialization", "signals2",
    "smart-ptr", "thread", "tokenizer", "units", "uuid", "variant",
)

LIB = utils.VendorLibrary(
    driver="uhd", note="takes a minute or more",
    name="uhd",
    source=utils.PATH_MOD / "uhd" / "vendor",   # the snapshot's CMakeLists.txt (it includes sources.cmake)
    files=("libuhd.so.4", "libuhd.so", "libuhd.4.dylib", "libuhd.dylib", "uhd.dll"),
    build_globs=("libuhd.so*", "libuhd*.dylib", "uhd.dll"),
    missing_hints=("libuhd", "uhd_"),
    help=("Install UHD from your package manager (e.g. `apt install libuhd-dev`), or install cmake, a C++17 "
          "compiler, Boost and the libusb-1.0 development files (e.g. `apt install cmake build-essential "
          "libboost-all-dev libusb-1.0-0-dev`) so pysdrlib can build its bundled copy."),
    # libuhd prints its own "[INFO] [B200] ..." lines to the console: errors only, unless the user chose a level (the
    # variable, or `pysdrlib server --uhd-log`). Its warnings are about steps on the way (a rate the clock can't give
    # before the clock moves, an odd decimation): the driver says what came of them, as warn.InvalidValue or a log line
    env=(("UHD_LOG_CONSOLE_LEVEL", "error"),),
    # Smaller: libuhd exports 2000 C++ symbols the extension never uses, and hiding all but its C API (uhd_*) lets the
    # linker drop what only they reached, and LTO takes more. A fifth smaller, and a B210 streams the same (measured to
    # 32 MS/s)
    bundle=utils.Bundle(deps=("libusb", "boost"), cflags="-flto=auto", ldflags="-flto=auto",
                        exports="{ global: uhd_*; local: *; };\n",
                        windows=("libusb", *(f"boost-{n}" for n in BOOST))),
)

def get():
    # uhd.h includes uhd/version.hpp, which UHD's build generates: the snapshot keeps that copy under generated/
    return utils.pybind_extension("uhd", VENDOR / "src/host/include", "uhd.h", extra_sources=("uhd_shim.c",),
                                  include_dirs=[VENDOR / "generated/include"])
