"""Build and load helpers for the RTL-SDR extension.

Like HackRF, the extension is compiled WITHOUT linking librtlsdr (only the vendored rtl-sdr.h is needed),
so packaging never builds the library. librtlsdr is found or built on the user's machine (`pysdrlib build rtl_sdr`)
when `pysdrlib.rtl_sdr` is first needed; see `utils.VendorLibrary`.
"""
from pathlib import Path

from . import utils

# USB radios `pysdrlib udev` writes rules for: (what it is, vendor id, product id pattern or None for all)
UDEV = (("RTL-SDR (RTL2832U)", "0bda", "2838|2832"),)

LIB = utils.VendorLibrary(
    driver="rtl_sdr",
    name="rtlsdr",
    source=utils.PATH_MOD / "rtl_sdr" / "vendor",   # CMake project wrapping the vendored librtlsdr
    files=("librtlsdr.so.0", "librtlsdr.so", "librtlsdr.0.dylib", "librtlsdr.dylib", "rtlsdr.dll"),
    build_globs=("librtlsdr.so*", "librtlsdr*.dylib", "rtlsdr.dll"),
    missing_hints=("librtlsdr", "rtlsdr_"),
    help=("Install librtlsdr from your package manager (e.g. `apt install librtlsdr0`), or install "
          "cmake and the libusb-1.0 development files (e.g. `apt install cmake libusb-1.0-0-dev`) "
          "so pysdrlib can build its bundled copy."),
    bundle=utils.Bundle(windows=("libusb",)),
)

def get():
    return utils.pybind_extension("rtl_sdr", Path("src/pysdrlib/rtl_sdr/vendor/librtlsdr/include"), "rtl-sdr.h")
