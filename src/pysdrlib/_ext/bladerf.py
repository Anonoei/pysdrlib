"""Build and load helpers for the bladeRF extension.

The extension is compiled WITHOUT linking libbladeRF (only the vendored libbladeRF.h is needed), so packaging never builds or
needs the library and wheels build anywhere. libbladeRF is found or built on the user's machine when `pysdrlib build bladerf`
is run (or, with PYSDRLIB_BUILD=auto, the first time `pysdrlib.bladerf` is imported); see `utils.VendorLibrary`. The bundled
copy is a trimmed snapshot of bladeRF's sources (see tools/vendor.py); building it takes under a minute and needs cmake, a C
compiler, `patch` and libusb. It needs no network and no Python.
"""
from pathlib import Path

from . import utils

VENDOR = Path("src/pysdrlib/bladerf/vendor")   # relative to the repository root, for setup.py

# USB radios `pysdrlib udev` writes rules for: (what it is, vendor id, product id pattern or None for all)
UDEV = (("bladeRF", "2cf0", None),)

LIB = utils.VendorLibrary(
    driver="bladerf",
    name="bladeRF",
    source=utils.PATH_MOD / "bladerf" / "vendor",   # the snapshot's CMakeLists.txt
    files=("libbladeRF.so.2", "libbladeRF.so", "libbladeRF.2.dylib", "libbladeRF.dylib", "bladeRF.dll"),
    build_globs=("libbladeRF.so*", "libbladeRF*.dylib", "bladeRF.dll"),
    missing_hints=("libbladerf", "bladerf_"),
    help=("Install libbladeRF from your package manager (e.g. `apt install libbladerf2`), or install cmake, a C compiler, "
          "`patch` and the libusb-1.0 development files (e.g. `apt install cmake build-essential patch libusb-1.0-0-dev`) "
          "so pysdrlib can build its bundled copy."),
    bundle=utils.Bundle(
        windows=("libusb", "pthreads"),
        # upstream expects the folder of a pthreads-win32 release, licence and all
        copies=(("share/pthreads/copyright", "pthreads/COPYING.LIB"),),
        cmake_args=("-DLIBUSB_SKIP_VERSION_CHECK=ON", "-DLIBUSB_HEADER_FILE={include}/libusb.h",
                    "-DLIBUSB_LIBRARIES={libusb}", "-DLIBPTHREADSWIN32_PATH={work}/pthreads",
                    "-DLIBPTHREADSWIN32_HEADER_FILE={root}/include/pthread.h",
                    "-DPTHREAD_LIBRARY={root}/lib/pthreadVC3.lib",
                    "-DPTHREAD_DLL={root}/lib/pthreadVC3.lib"))   # (static: there is no DLL to ship),
)

def get():
    return utils.pybind_extension("bladerf", VENDOR / "host/libraries/libbladeRF/include", "libbladeRF.h")
