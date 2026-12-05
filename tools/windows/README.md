# Building on Windows x86_64

Windows wheels carry no radio extensions yet. This is what a trial build needed (2026-12-04, Windows 11 26200): every
driver's extension linked, imported and ran `find()` with no radio attached. Nothing has streamed on Windows.

## Required on the host

| What | Version used | Notes |
| --- | --- | --- |
| Visual Studio Build Tools, C++ workload | 18 (MSVC 14.52) | its `vcvars64.bat`, CMake 4.3 and Ninja are used |
| Windows SDK | 10.0.26100 | |
| git | | to clone vcpkg |
| Python | 3.14.10 (64-bit) | with `pybind11` 3.1.0, `numpy` 2.5.5, `setuptools` 84.2.1, `pytest` for tests |
| [vcpkg](https://github.com/microsoft/vcpkg) | shallow clone, 2026-12 | `bootstrap-vcpkg.bat -disableMetrics` |

## vcpkg packages

```
vcpkg install pkgconf
vcpkg install --triplet x64-windows-static-md libusb pthreads fftw3 boost-algorithm boost-asio boost-assign ^
    boost-bind boost-chrono boost-circular-buffer boost-container boost-crc boost-date-time boost-dll ^
    boost-dynamic-bitset boost-endian boost-filesystem boost-format boost-function boost-graph boost-heap boost-icl ^
    boost-interprocess boost-lexical-cast boost-lockfree boost-math boost-numeric-conversion boost-optional ^
    boost-property-tree boost-signals2 boost-smart-ptr boost-thread boost-tokenizer boost-units boost-uuid ^
    boost-variant
```

Versions used: libusb 1.0.30, pthreads (PThreads4W) 3.0.0, fftw3 3.3.11, Boost 1.92.0, pkgconf 3.0.3.

| Driver | Needs |
| --- | --- |
| HackRF, RTL-SDR | libusb |
| bladeRF | libusb, pthreads |
| UHD | libusb, Boost, pkgconf |
| RX-888 | fftw3, pkgconf, and Cypress's CyUSB3 driver to reach the radio |

To use a radio, Windows also needs a driver bound to it: WinUSB (installed with Zadig) for the libusb radios.

## What the trial needed

Common CMake arguments: `-G Ninja -DCMAKE_TOOLCHAIN_FILE=<vcpkg>\scripts\buildsystems\vcpkg.cmake
-DVCPKG_TARGET_TRIPLET=x64-windows-static-md`. UHD, RTL-SDR and RX-888 also need `-DPKG_CONFIG_EXECUTABLE` pointing at
`<vcpkg>\installed\x64-windows\tools\pkgconf\pkgconf.exe` (and `PKG_CONFIG_PATH` at the triplet's `lib\pkgconfig`).
Each extension then links against its library's import `.lib`, which `pybind_extension` doesn't do yet.

| Driver | Library | Changes a port needs |
| --- | --- | --- |
| HackRF | builds | `-DLIBUSB_INCLUDE_DIR`, `-DLIBUSB_LIBRARY` |
| RTL-SDR | builds | none |
| bladeRF | builds | `-DLIBUSB_SKIP_VERSION_CHECK=ON`, `-DLIBUSB_HEADER_FILE`, `-DLIBUSB_LIBRARIES`, `-DLIBPTHREADSWIN32_PATH` (a folder holding `COPYING.LIB`), `-DLIBPTHREADSWIN32_HEADER_FILE`, `-DPTHREAD_LIBRARY`, `-DPTHREAD_DLL`: handle in `tools/vendor/bladerf/CMakeLists.txt` |
| UHD | builds | `UHD_SYS_CONF_FILE` has no Windows value in `tools/vendor/uhd/CMakeLists.txt` |
| RX-888 | static `SDDC_CORE` target only | the shared wrapper compiles Linux's libusb crash guard (`usb_guard.cpp`, `--wrap`) and exports nothing for MSVC; `usb_device_count_devices` (device count) exists only on Linux; upstream uses Cypress's CyAPI here, not libusb |
