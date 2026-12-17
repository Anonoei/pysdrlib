"""Ettus USRPs through UHD's C API: the B2xx family (B200/B210, on USB) and, **experimentally**, the X310 and X410 (on a network).

| Driver | Class | Radios | Link |
| --- | --- | --- | --- |
| `b210` | `B210` | B200, B210, B200mini, B205mini | USB 3 |
| `x310` | `X310` | X300, X310 | 1/10 GbE, PCIe (Linux) |
| `x410` | `X410` | X410 | 10/25/100 GbE |

`uhd` is the family name of all three (`pysdrlib.devices`): they share this package, one libuhd and one interface, and
`open("uhd")` opens the radio found as its model: a B2xx on USB, or with `addr=` the one at that address.
`find("uhd")` lists them all, and `"uhd@<serial>"` and `"radiohost/uhd"` work too. What is listed or hosted says the
model (`b210`, `b210-0`). `pysdrlib build uhd`, the images and the `UHD_*` variables are for all of them.

The sections below describe the B2xx; [X310 and X410](#x310-and-x410) says what differs.

```python
import pysdrlib
from pysdrlib import units
sdr = pysdrlib.open("uhd")                 # or "b210", or pysdrlib.find("uhd")[0].open()
sdr.set_rx_freq(915e6); sdr.set_rx_sample_rate(10e6); sdr.set_rx_gain(units.dB(40))
sdr.start_rx(); x = sdr.read(1_000_000)    # complex64

sdr.start_tx(); sdr.write(tone)            # complex64, full scale is +-1; sdr.get_tx_stats()
```

| | |
|---|---|
| Frequency | 50 MHz - 6 GHz |
| Sample rate | 200 kS/s - 61.44 MS/s (about 32 MS/s sustained over USB 3 with Python in the loop) |
| Channels | B210: 2 RX, 2 TX (`start_rx(channels=(0, 1))`, `start_tx(channels=(0, 1))`); B200: 1 |
| Gain | one stage per direction, the AD9361 PGA: RX 0-76 dB (1 dB), TX 0-89.75 dB (0.25 dB); `set_rx_gain_mode("agc")` for RX AGC |
| Antennas | RX: `TX/RX`, `RX2`. TX: `TX/RX` |
| Bandwidth | 200 kHz - 56 MHz analog filter, per direction |
| Settings | `dc_offset_auto`, `iq_balance_auto`, `time_source`, `master_clock_rate` |
| Clock | `internal`, `external`, `gpsdo` (`set_clock_source`) |
| Extras | `sensors()` (lo_locked, temp, rssi, ref_locked), `get_time()`/`set_time()`, `open(args="type=b200,...")` |

## Setup
A Linux wheel carries libuhd (from source: `pysdrlib build uhd`). A B2xx also needs images from the host: USB firmware
before it can be found, and an FPGA image each time it powers up. `pysdrlib images` fetches the ones the attached radio
needs (`pysdrlib.images`; `PYSDRLIB_IMAGES=auto` fetches on open); a system's UHD images work too, and `UHD_IMAGES_DIR`
points at your own (a third-party board may need its maker's image). The first open is slow: through a server, allow a longer `timeout`. On Linux, add a udev rule if you don't have
permission to use it, and replug it:
```text title="/etc/udev/rules.d/60-usrp-b2xx.rules"
SUBSYSTEM=="usb", ATTRS{idVendor}=="2500", MODE="0660", TAG+="uaccess"
```

## Nothing on the air until `start_tx`
The AD9361 calibrates its transmitter by sending a tone through it: a short carrier pulse at the transmit frequency (two,
11 ms apart, 0.4 ms each; measured with a second B210 at the minimum transmit gain, where it stood far above the
transmission itself). UHD does it when a transmit stream is created, when the transmitter is tuned 100 MHz or more from
where it last calibrated, and when the radio is opened. pysdrlib's UHD (a patch of the vendored AD9361 driver) never does:
a B2xx puts nothing on the air until `start_tx` and `write`, and a program that only receives never makes a pulse. Until
it is calibrated, the transmitter's I/Q balance keeps the AD9361's reset values: a tone's mirror image stood 36 dBc below it
(measured at the minimum gain, a tone 100 kHz above the carrier). `calibrate_tx()` runs the calibration at the frequency the
transmitter is tuned to (and puts the pulse on the air, when you asked): the image fell to 49 dBc, and stays there (the chip
keeps it) until the transmitter is tuned 100 MHz or more away. It does not touch the LO leakage, a carrier at 32 to 36 dBc
below the tone at the minimum gain, which does not change with the gain. `PYSDRLIB_UHD_TX_CAL=auto` in the environment (read each time the calibration would run)
brings UHD's own back, at every start of a transmit stream.

## Connectors
Names for a [frontends](../guide/frontends.md#ports) `ports` table, checked on one B210-compatible board:

| Label | Channel | Receive antenna | Transmit antenna |
|---|---|---|---|
| RX1 | 0 | `RX2` | |
| TRX1 | 0 | `TX/RX` | `TX/RX` |
| RX2 | 1 | `RX2` | |
| TRX2 | 1 | `TX/RX` | `TX/RX` |

UHD refuses two receive channels with one transmit channel, and one with two. On the board checked, receiving on
`TX/RX` while anything transmitted read the same as `RX2`.

On that board a two-channel receive stream also returned the channels in each other's rows (in plain UHD too; one
channel was correct; two-channel transmit wasn't checked). Correct it with `set_rx_order([1, 0])` or
[`rx_order`](../guide/frontends.md#receive-order).

## Clocks and rates
The master clock is chosen from the sample rate (an even multiple of it in the AD9361's 25-61.44 MHz range) unless
`master_clock_rate` is set; changing it pauses the streams. RX and TX run from the one clock, so it is chosen to give
both rates where it can. Where it can't, the rate just set wins: the other direction's becomes what UHD makes of it
(read it back; a warning says so). While receiving, a TX rate (or TX channel count) that would move the clock raises
`err.Busy` instead, so a receive stream is never interrupted by the transmitter's settings: `stop_rx()` first.

**Two channels.** A B210 has two RX and two TX channels (frontends A and B; a B200 has one). Every control takes
`channel`:
```python
sdr.set_rx_gain(units.dB(50), channel=1); sdr.set_rx_antenna("TX/RX", channel=1)
sdr.set_tx_freq(915e6)                 # RX stays where it was
sdr.start_rx(channels=(0, 1)); x = sdr.read(65536, channel=(0, 1))     # (2, 65536): the same instants
sdr.start_tx(channels=(0, 1)); sdr.write(np.stack((a, b)))              # sent sample for sample together
```
The AD9361 has one RX and one TX synthesizer: a frequency is shared by a direction's channels (`caps.shared`), and the
driver tunes both channels' DSP alike, so they stay phase coherent (measured: the phase between them steady to 0.1 deg).
A stream's channels share its rate. With two channels the master clock is at most 30.72 MHz (UHD's limit), so the
driver picks a power-of-two multiple of the rate under it (10 MS/s: 20 MHz); 30.72 MS/s per channel is the most.
A two-channel stream starts on a timed command so both start on the same sample.

Received samples carry the radio's time: `read(..., meta=True)` gives `RxMeta.hw_time`, the device time of the block's
first sample (UHD's `time_spec`; set it with `set_time()`, or from a PPS/GPS `time_source`). The driver stamps the
stream when it starts and again wherever samples were lost, so it stays exact across overflows. A `FileSink` SigMF
recording takes its `core:datetime` from it when the clock holds a date. (Not yet checked on hardware.)

On the unit this was tested with, two-channel streams sometimes stop with UHD's `accum_timeout` control error (about
1 start in 8-16, the same with UHD's own `rx_samples_to_file --channels 0,1`): `read` raises `err.StreamStalled`; close
and reopen the device. Single-channel streams were not affected.

## X310 and X410

The libuhd pysdrlib carries and builds drives these as well as the B2xx.

**Experimental.** These classes were written from UHD's documentation and tested on a fake driver, not on a radio: expect
to find things wrong (the first `open` says so). Reports are welcome.

```python
sdr = pysdrlib.open("uhd", addr="192.168.10.2")           # or "x310", "x410": the model
sdr.initialize(freq=2.4e9, rate=100e6)
sdr.set_rx_rf_gain(20)                                     # or set_rx_gain(units.dB(20))
sdr.start_rx(channels=(0, 1)); x = sdr.read(65536, channel=(0, 1))

for info in pysdrlib.find(addresses=["192.168.10.2"]):     # network radios are only looked for where you say
    print(info.driver, info.label)                          # "x310 UHD X310 3125A1F"
```

- **The FPGA image on the radio must match the libuhd** (4.10.0.0 for pysdrlib's copy): UHD says so when it doesn't.
  `pysdrlib images` doesn't fetch or flash these; use UHD's `uhd_images_downloader` and `uhd_image_loader`, or load your
  system's libuhd instead to match the image on the radio (`PYSDRLIB_SYSTEM_LIBS=uhd`).
- **Finding.** `pysdrlib.find()` never touches a network: it lists B2xx on USB. Give `addresses=` to also ask those
  hosts. `pysdrlib.open("uhd", addr=...)` and `open_args` (`serial`, `addr`, `args="master_clock_rate=184.32e6"`) go into
  UHD's device address.
- **What they have.** Channels, gains, frequency and bandwidth come from the radio when it is opened (`sdr.caps`): they depend
  on the daughterboards (X310: UBX, SBX, CBX...) or the ZBX (X410). Each channel has its own LO (`set_rx_freq(f,
  channel=1)`); a stream's channels share a rate. One overall gain per channel, `RF`; no AGC, no bias tee. `sensors()`,
  `get_time()`, `set_time()`, `set_clock_source()` and the `time_source` setting are as on a B2xx.
- **Rates.** UHD rounds a rate to what the master clock gives: read back what `set_rx_sample_rate` returns. The link
  limits the rate (10 GbE: 200 MS/s of sc16; 1 GbE: about 25). Converting 100 MS/s and more to complex64 in the host is
  heavy; watch `sdr.stats` and `warn.Dropped`.
- **Not measured.** `RETUNE_SAMPLES` and `RETUNE_SETTLE` are estimates, and nothing here was timed on a radio.

## Libraries
`csrc/pysdrlib_native/uhd/uhd_shim.c` is a plain-C face on UHD's C API: `<uhd/uhd.h>` pulls in UHD's C++ headers and Boost when
included from C++, so only the shim sees UHD and the extension builds without Boost. libuhd itself is the wheel's bundled copy, or in an install from
source the system one if installed, else built (`pysdrlib build uhd`) from a trimmed snapshot of UHD's sources in `uhd/vendor/` (the B2xx, X300/X310 and X410; no network
or Python needed, just cmake, a C++17 compiler, Boost and libusb). `tools/vendor.py` regenerates the snapshot from upstream.

- How-to [pysdr USRP](https://pysdr.org/content/usrp.html)
- Stand-alone implementation: [uhd](https://github.com/EttusResearch/uhd)
"""
from .. import logger
from .._ext import uhd as ext
from .._ext import utils

B210 = utils.import_device(__name__, ".uhd", "B210", ext.LIB)
X310 = utils.import_device(__name__, ".uhd", "X310", ext.LIB)
X410 = utils.import_device(__name__, ".uhd", "X410", ext.LIB)
DRIVERS = {"b210": "B210", "x310": "X310", "x410": "X410"}   # the drivers "uhd" is the family name of

_log = logger.new("uhd")

def _driver_of(address: dict):
    """The driver a UHD device address (its type, product...) is listed under, or None for a radio pysdrlib has no class for"""
    kind = (address.get("type") or "").lower()
    product = (address.get("product") or "").lower()
    if kind == "b200" or product.startswith("b2"):
        return "b210"
    if kind == "x300" or product.startswith(("x300", "x310")):
        return "x310"
    if kind == "x4xx" or product.startswith("x4"):
        return "x410"
    return None

def find(addresses=None):
    """[DeviceInfo] of the USRPs attached: B2xx on USB, always; X3xx and X4xx on a network only at `addresses` (a host,
    or a list of them), as UHD finds them by asking that address"""
    from ..devices import DeviceInfo
    from . import images, lib
    if images.prepare_find():
        _log.warning("a USRP is attached on USB, but UHD can't see a B2xx without its firmware: %s", images.HELP)
    if isinstance(addresses, str):
        addresses = [addresses]
    queries = ["type=b200"] + [f"addr={a}" for a in addresses or ()]   # not UHD's own search: it broadcasts on every network
    found = []
    for query in queries:
        for d in lib.uhd.find(query):
            driver = _driver_of(d)
            if driver is None:
                continue
            product = d.get("product") or d.get("type") or "USRP"
            serial = d.get("serial") or None
            open_args = {k: v for k, v in (("serial", serial), ("addr", d.get("addr"))) if v}
            label = f"UHD {d.get('name') or product}"   # (the serial has a field of its own)
            info = DeviceInfo(driver, label, serial, len(found), open_args, dict(d))
            if info not in found:
                found.append(info)
    return found

def find_for(open_args):
    """[DeviceInfo] of the USRPs that `open` with these arguments could open: a B2xx on USB, or with an address (`addr`,
    or in `args`) the radio there. With PYSDRLIB_IMAGES=auto, the firmware a B2xx needs to be seen is fetched first"""
    from . import images
    images.prepare_family()
    args = dict(p.split("=", 1) for p in str(open_args.get("args") or "").split(",") if "=" in p)
    addr = open_args.get("addr") or args.get("addr")
    units = find(addr)
    if addr:
        units = [u for u in units if "addr" in u.open_args]
    if args.get("serial"):
        units = [u for u in units if u.serial == args["serial"]]
    return units
