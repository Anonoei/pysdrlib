"""RX-888 (and the other SDDC radios) through ExtIO_sddc's core (receive only).

- Stand-alone implementation: [ExtIO_sddc](https://github.com/ik1xpv/ExtIO_sddc)
- Wraps ExtIO_sddc's `Core` (`RadioHandlerClass`), which also drives the BBRF103, RX888 mkII/mkIII, RX999 and HF103.
  Only the RX888 has been tested. Its DDC is pysdrlib's own, in place of Core's (which needs FFTW)

## Specs
- Frequency (10 kHz - 1.75 GHz)
  - Below half the ADC rate (32 MHz) the ADC samples the HF input directly; above it the VHF/UHF tuner is used
- Sample rate (10 kHz - 32 MHz, any): the 64 MHz ADC's real samples cross USB, and pysdrlib's DDC (`pysdrlib.base.lib._samples.Ddc`)
  makes I/Q of them at the rate set, centred on the frequency set: tuned to within a hertz or two, 80% of the rate flat (100 dB down
  outside it)
- A rate change while streaming restarts the stream: what goes by meanwhile (a few tenths of a second) shows as lost
  samples (`RxMeta.gaps`)
- Samples (complex float32, from the ADC's 16 bit samples): an ADC's full-scale tone comes out at amplitude 1, on every
  model
- Gain (dB, in model/input dependent steps; the driver snaps to the nearest, and the gain returned and reported is the
  one set, 0 for a stage the active input lacks)
  - RF: HF attenuator (-31.5 - 0) / tuner RF gain (0 - 49.6)
  - IF: HF VGA (about -25 - 33) / tuner IF gain (-4.7 - 40.8). The original RX888 has no IF stage on HF
  - `set_rx_gain` puts what the IF stage can't supply on the RF stage
- Bias-T (active input), ADC dither, ADC randomizer, PGA

## Setup
Build the library if the system has none: `pysdrlib build extio` (needs `cmake`, a C++17 compiler and the libusb-1.0
development files).

The RX888 boots as a bare USB bootloader and the driver uploads its firmware.
On Linux, add a udev rule (before `70-uaccess.rules`), and replug the device:
```text title="/etc/udev/rules.d/60-rx888.rules"
SUBSYSTEM=="usb", ATTRS{idVendor}=="04b4", ATTRS{idProduct}=="00f1|00f3", MODE="0660", TAG+="uaccess"
```

Run `sudo udevadm control --reload-rules` to reload udev rules

On Windows (the wheel carries the library), bind the WinUSB driver with [Zadig](https://zadig.akeo.ie/), twice: to the
radio as it powers up (`04B4:00F3`), and again to what it turns into once pysdrlib has loaded its firmware
(`04B4:00F1`), so the first open on a new machine fails. Cypress's driver, which other SDDC software installs, is not
used. Not yet tried with a radio on Windows.
"""
from .._ext import extio as ext
from .._ext import utils

RX888 = utils.import_device(__name__, ".rx888", "RX888", ext.LIB)
Device = RX888

def find():
    """[DeviceInfo] of the RX-888s attached. The driver has no serial numbers and opens the first one it finds"""
    from ..devices import DeviceInfo
    from . import lib
    return [DeviceInfo("extio", "RX-888", None, i, {}, {"openable": i == 0}) for i in range(lib.extio.device_count())]
