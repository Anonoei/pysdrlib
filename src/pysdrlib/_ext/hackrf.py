"""Build and load helpers for the HackRF extension.

The extension is compiled WITHOUT linking libhackrf (only the vendored hackrf.h is needed), so
packaging never builds or needs the library and wheels build anywhere. libhackrf is found or built on
the user's machine when `pysdrlib build hackrf` is run (or, with PYSDRLIB_BUILD=auto, the first time
`pysdrlib.hackrf` is imported); see `utils.VendorLibrary`.
"""
from pathlib import Path

from . import utils

# USB radios `pysdrlib udev` writes rules for: (what it is, vendor id, product id pattern or None for all)
UDEV = (("HackRF One", "1d50", "6089"),)

LIB = utils.VendorLibrary(
    driver="hackrf",
    name="hackrf",
    source=utils.PATH_MOD / "hackrf" / "vendor" / "libhackrf",   # vendored libhackrf (CMake project)
    files=("libhackrf.so.0", "libhackrf.so", "libhackrf.0.dylib", "libhackrf.dylib", "hackrf.dll"),
    build_globs=("libhackrf.so*", "libhackrf*.dylib", "hackrf.dll"),
    missing_hints=("libhackrf", "hackrf_"),
    help=("Install libhackrf from your package manager (e.g. `apt install libhackrf0`), or install "
          "cmake and the libusb-1.0 development files (e.g. `apt install cmake libusb-1.0-0-dev`) "
          "so pysdrlib can build its bundled copy."),
    bundle=utils.Bundle(windows=("libusb", "pthreads"),
                        cmake_args=("-DLIBUSB_INCLUDE_DIR={include}", "-DLIBUSB_LIBRARY={libusb}")),
)

def get():
    return utils.pybind_extension("hackrf", Path("src/pysdrlib/hackrf/vendor/libhackrf/src"), "hackrf.h")
