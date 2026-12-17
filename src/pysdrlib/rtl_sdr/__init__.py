"""RTL-SDR dongles through librtlsdr (receive only).

- How-to [pysdr RTL-SDR](https://pysdr.org/content/rtlsdr.html)
- Stand-alone implementation: [pyrtlsdr](https://github.com/pyrtlsdr/pyrtlsdr)
- Specs [rtl-sdr.com](https://www.rtl-sdr.com/about-rtl-sdr/)
- Wraps [librtlsdr](https://github.com/osmocom/rtl-sdr). Tested with an RTL-SDR Blog V4 (R828D tuner).

## Specs
- Frequency (24 MHz - 1.766 GHz): the R820T/R820T2/R828D tuner on nearly every current dongle. The older E4000 and FC00xx tuners cover other ranges.
  An RTL-SDR Blog V4 or V4L tunes from 500 kHz (librtlsdr switches its upconverter in below 28.8 MHz); `caps.freq` says so
  once it is open
- Sample rate (225,001 - 300,000 Hz and 900,001 - 3.2 MHz): rates between the two ranges snap to the nearest edge. Over about 2.56 MHz a dongle usually drops samples: the
  RTL2832U's limit, not the port's (it is a USB 2.0 device, and a USB 3 port is no faster for it)
- Samples (complex uint8, offset binary, converted to complex64)
- Gain (dB): one tuner gain, `set_rx_rf_gain` (same as `set_rx_gain`), 0 - 49.6 in uneven steps; the driver snaps to the nearest.
  `set_agc(True)` (or `set_rx_gain_mode("agc")`) lets the tuner choose instead, until a gain is set
- Bias-T (RTL-SDR Blog V3 and V4 only), frequency correction in ppm (`set_freq_correction`)
- `open(serial_number=None, index=0)` picks a dongle when several are attached
- Samples arrive in USB transfers of about 5 ms (sized to the rate when receiving starts; librtlsdr's own are 55 ms at
  2.4 MS/s), so a `flush` or a change made with `flush=True` waits about 15 ms plus the change itself. Each USB control
  transfer takes some ms (9 on one host: a gain change there is 44 ms, a flushed gain step 86 ms, a gain search about 2 s).
  Shorter transfers gain little and cost CPU (2 ms: 3 ms quicker, 2.6% of a core against 1.6%)
- On some hosts USB stalls the first control transfer after a pause while samples stream (`LIBUSB_ERROR_PIPE`, -9;
  an RTL-SDR Blog V4 in an LXC container, after about a second, every time). The driver retries a gain, frequency,
  rate, correction or bias-T change once, so only librtlsdr's own log (`rtlsdr_demod_write_reg failed with -9`) shows it

## Setup
Build the library if the system has none: `pysdrlib build rtl_sdr` (needs `cmake`, a C compiler and the libusb-1.0
development files).

The bundled build detaches the kernel's DVB driver (`dvb_usb_rtl28xxu`) while the dongle is in use, and reattaches it afterwards. A system `librtlsdr` built without that fails to open the dongle until you blacklist the module.
On Linux, add a udev rule (before `70-uaccess.rules`) if you don't have permission to use the dongle, and replug it:
```text title="/etc/udev/rules.d/60-rtlsdr.rules"
SUBSYSTEM=="usb", ATTRS{idVendor}=="0bda", ATTRS{idProduct}=="2838|2832", MODE="0660", TAG+="uaccess"
```

Run `sudo udevadm control --reload-rules` to reload udev rules

In an unprivileged container (a Proxmox LXC with the host's `/dev/bus/usb` bind-mounted), both go on the host. There
the device node belongs to `nobody` and `uaccess` grants nothing, so the host's rule is the one above with
`MODE="0666"` in place of `MODE="0660", TAG+="uaccess"` (these IDs opened to everyone), and the host keeps its DVB-T
drivers off the dongle:
```text title="/etc/modprobe.d/blacklist-rtl-sdr.conf (on the host)"
blacklist dvb_usb_rtl28xxu
blacklist rtl2832
blacklist rtl2832_sdr
blacklist rtl2830
```
Apply the rule with `udevadm control --reload` and `udevadm trigger --action=change --subsystem-match=usb
--attr-match=idVendor=0bda` on the host (or replug). With it, the bundled build detaches a DVB driver the host has
already bound, from inside the container; the blacklist stops the host binding it again at the next boot or replug.
Without the rule, `find()` lists the dongle with no serial, and opening it fails.
"""
from .._ext import rtl_sdr as ext
from .._ext import utils

RTLSDR = utils.import_device(__name__, ".rtlsdr", "RTLSDR", ext.LIB)
Device = RTLSDR

def find():
    """[DeviceInfo] of the RTL-SDR dongles attached"""
    from ..base import lifetime
    from ..devices import DeviceInfo
    from . import lib
    found = []
    units = [lib.rtl_sdr.device_info(i) for i in range(lib.rtl_sdr.device_count())]
    serials = [u[3] for u in units]
    for i, (name, manufacturer, product, serial) in enumerate(units):
        # Many dongles share a serial (00000001): those are opened by their position instead
        args = {"serial": serial} if serial and serials.count(serial) == 1 else {"index": i}
        found.append(DeviceInfo("rtl_sdr", name or f"{manufacturer} {product}".strip(), serial or None, i, args,
                                {"manufacturer": manufacturer, "product": product}))
    return lifetime.name_open_units(found, Device)
