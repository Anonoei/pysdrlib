# Installing

```
pip install pysdrlib
pip install pysdrlib[remote]     # also use radios on another machine (ZeroMQ, and zeroconf to find servers)
```

pysdrlib runs on Python 3.10 to 3.15.

`pysdrlib update` (or `python -m pysdrlib update`) installs the latest release with that Python's pip, keeping the
`remote` extra, or says you have it already. It leaves a copy installed from source alone. Afterwards it lists the vendor
libraries, to rebuild any that are stale; restart whatever was running pysdrlib, such as a server.

Samples come out as `complex64` from every radio. A radio also needs its vendor's library (libhackrf, libuhd,
libbladeRF...): pysdrlib uses the one your system has, or builds the copy that ships with it.

## Depending on pysdrlib

A program that uses pysdrlib asks what it needs rather than pinning a release. Calls are added with defaults and
removed only after a release that warned, so `pysdrlib>=0.10,<1` is the whole pin, and the rest is asked at run time:

```python
import pysdrlib
pysdrlib.require_api(2)                  # ImportError unless the library has what level 2 added
if pysdrlib.has("read.at_gain"):         # a call, or a keyword of one: say "tune_rx", "stream.context"
    x = sdr.read(65536, at_gain=gain)
else:
    x = sdr.read(65536)                  # what an older release does
```

`pysdrlib.API_LEVEL` goes up by one whenever `Device`'s calls change, and the changelog says which level each feature came
in. `pysdrlib.require("0.10")` is the same check against a release number.

## Vendor libraries

```
pysdrlib build              # where each driver's library is: installed, built before, or missing
pysdrlib build hackrf       # build one
pysdrlib build --all        # build every one that is missing, or built from older sources
```

Importing a driver never builds anything by itself. Without its library it fails with a message that says to run the
command above. (`PYSDRLIB_BUILD=auto` in the environment restores building on first use, and `find(build=True)` builds
what is missing.) Building is done out of the source tree into a cache (inside the installed package where that is
writable, else per-user; `PYSDRLIB_CACHE=DIR` chooses it) and installs nothing system-wide.
It compiles as many files at once as there are processors and memory for (1 GiB each);
`CMAKE_BUILD_PARALLEL_LEVEL=N` sets the number, if a build still runs out of memory.
`find()` only asks the drivers whose library is there.

A Linux wheel from PyPI (x86_64 and aarch64) carries every one of these libraries built, so there is nothing to build
or install: `pysdrlib build` shows them as `bundled`. A Windows wheel carries them too (on Windows, only the HackRF's
receive has been tried on a radio, and an X300/X310 is reached over Ethernet, not PCIe). Windows needs Microsoft's
[Visual C++ Redistributable](https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist), which most PCs have;
a radio there needs the WinUSB driver bound to it,
with [Zadig](https://zadig.akeo.ie/) where Windows doesn't do it by itself. The bundled copy is used even where the system has its own;
`PYSDRLIB_SYSTEM_LIBS=1` (or names, `uhd,hackrf`) loads the system's first. The rest of
this section is for an install from source, and for macOS.

Prebuilt `librtlsdr` / `libhackrf` / `libsddc_core` / `libuhd` / `libbladeRF` packages can be installed instead of
building them.

!!! warning
    Don't rebuild a library a running program (a server included) has loaded: it can crash it.

In a source checkout, `pysdrlib build` also compiles pysdrlib's own C++ extensions in place (the sample conversion
and the drivers'), those whose sources changed: run it after a `git pull`.

## Build dependencies

Building needs `cmake`, a C++17 compiler, `pkg-config` and `libusb`, plus **boost** for UHD or
`patch` for the bladeRF (part of the compiler packages below on most systems; install `patch` where it isn't):

| System | Command |
| --- | --- |
| Debian/Ubuntu | `sudo apt install build-essential pkg-config cmake libusb-1.0-0-dev` + `libboost-all-dev` (UHD) |
| Fedora/RHEL | `sudo dnf install gcc-c++ cmake pkgconf-pkg-config libusb1-devel` + `boost-devel` |
| Arch | `sudo pacman -S base-devel cmake libusb` + `boost` |
| openSUSE | `sudo zypper install gcc-c++ cmake pkg-config libusb-1_0-devel` + `boost-devel` |
| Alpine | `apk add build-base cmake pkgconf libusb-dev` + `boost-dev` |
| macOS (Homebrew) | `brew install cmake pkg-config libusb` + `boost` |

## Per radio

`pysdrlib ls` shows the radios found, any radio on the USB bus that couldn't be used (and why), and any driver not looked for because its library is missing. Each driver's page says what the radio needs beyond its library:

- [RTL-SDR](../api/rtl_sdr.md): a udev rule, and the kernel's DVB driver (the bundled build detaches it).
- [RX-888](../api/extio.md): a udev rule; the driver uploads the firmware.
- [USRP B2xx](../api/uhd.md): UHD's firmware and FPGA images. `pysdrlib images` fetches the ones the attached radio
  needs ([`pysdrlib.images`](../api/images.md)); `PYSDRLIB_IMAGES=auto` lets opening it do that. The X310 and X410 on a
  network need an FPGA image on the radio that matches the libuhd.
- [bladeRF](../api/bladerf.md): an FPGA image, only if none is in the radio's flash (`pysdrlib images bladerf`).
- [HackRF](../api/hackrf.md): nothing more.
- [TCP IQ](../api/tcpiq.md), [UDP IQ](../api/udpiq.md), [sim](../api/sim.md), [file](../api/file.md): nothing.

USB access: on Linux `pysdrlib udev` prints the rules every USB radio needs, and `pysdrlib udev --install` writes
them, asking sudo for it ([`pysdrlib.udev`](../api/udev.md)). The udev rules on those pages use `TAG+="uaccess"` (whoever is logged in at the machine). For a service or
an SSH login, grant a group instead (`GROUP="plugdev", MODE="0660"`). Reload with `sudo udevadm control
--reload-rules` and replug. In a container ([Docker](docker.md#udev)), the rules go on the host; in an unprivileged one (LXC) the device nodes
belong to `nobody`, so the host's rule needs `MODE="0666"` (keep it to the radio's USB IDs: see its page).

## Checking it

```
pysdrlib info                                    # what is ready, and the command that fixes what isn't
pysdrlib bench                                   # how fast this machine converts and records, format by format
```

`pysdrlib info` reports the version and whether it is a wheel or a source checkout. Then the compiled extensions, each
driver's vendor library (bundled, cached, stale or missing), the udev rules, the FPGA and firmware images and the radios
found. A radio on USB that didn't answer is listed, with the reason. Last come the optional packages and the
`PYSDRLIB_*` variables set. It ends with a "To do" list, each line with the command that fixes it; `--json` gives the
same as JSON. `pysdrlib build` runs it when a build is done.

`pysdrlib completion bash` (or `zsh`) prints a completion script for the commands, their options and the drivers:
`pysdrlib completion bash > ~/.local/share/bash-completion/completions/pysdrlib`.

Then the [quickstart](receiving.md).
