"""HackRF One through libhackrf: receive and transmit, half-duplex.

- How-to [pysdr HackRF](https://pysdr.org/content/hackrf.html)
- Stand-alone implementation: [python_hackrf](https://github.com/GvozdevLeonid/python_hackrf)
- Specs [hackrf.readthedocs](https://hackrf.readthedocs.io/en/latest/hackrf_one.html)
- Gain control [hackrf.readthedocs](https://hackrf.readthedocs.io/en/latest/setting_gain.html)
- Minimum sample rate [hackrf.readthedocs](https://hackrf.readthedocs.io/en/latest/sampling_rate.html)

## Specs
- Frequency (1 MHz - 6 GHz)
- Sample rate (2 MHz - 20 MHz)
- Samples (complex int 8)
- Amplifiers
  - Receive
    - RF [amp] (0 or 11, default=0)
    - IF [lna] (0-40:8, default=16)
    - baseband [vga] (0-62:2, default=16)
  - Transmit
    - RF [amp] (0 or 11, default=0)
    - IF [txvga] (0-47:1, default=0)

The RF amp is one switch used both ways: the receive and transmit RF gains are kept apart, and the one of the
direction being started is applied (`start_rx`, `start_tx`). While neither streams, the switch follows the last one set.

There is one baseband filter. libhackrf chooses its width at each sample rate change; once `set_rx_bandwidth` or
`set_tx_bandwidth` has been called, the width chosen last is put back after a rate change.

## Receive spurs
Some peaks in a received spectrum are made by the radio, not heard. The figures here are from two HackRF Ones with
nothing on the antenna port (RF amp off, 2 kHz bins); levels are dB over the noise floor, and other units may differ.

**Centre spike.** The LO leaks through as a peak about 6 kHz wide at exactly `freq`, 30-51 dB over the floor. The gain
settings don't change its level in dBFS, so more gain raises the floor towards it. Either:

- set `sdr.dc_correction = True`, which subtracts it from what `read` returns (1-8 dB was left)
- or tune off to one side of the signal, so the spike lands beside it. To bring the signal back to the centre, shift
  it yourself (`sweep(..., offset=)` does this for a sweep):

```python
offset = 250e3                       # wider than half the signal, and inside the baseband filter
sdr.initialize(freq=100e6 + offset, rate=2e6)
x, m = sdr.read(65536, meta=True)    # the signal is at -offset, the spike at 0
x *= np.exp(2j * np.pi * offset / m.rate * (m.index + np.arange(len(x)))).astype(np.complex64)
```
The shift is continuous from block to block while no samples are lost. It moves everything up by `offset`, so the
highest `offset` Hz of what was received wraps around to the bottom of the spectrum.

**Other spurs.** Many sit on whole MHz. Of those checked (five sample rates, three LO positions):

| Spur | When it showed | What to do |
| --- | --- | --- |
| 16 MHz | strongly only at 16 MS/s | use another sample rate |
| 4072.5 MHz, 5160 MHz | with the LO 1 MHz above it | tune elsewhere |
| 50 MHz, 100 MHz | one unit: only at some rates (10 and 12.5 MS/s; 100 MHz at 20 too). The other: always | try another rate |
| 480 MHz, 2680 MHz | at every rate and LO tried | can't be avoided |

`tools/dev/hackrf_spurs.py` (in the repository) looks for them on your own unit.

## Setup
Build the library if the system has none: `pysdrlib build hackrf`. On Linux, add a udev rule if you don't have
permission to use it, and replug it:
```text title="/etc/udev/rules.d/60-hackrf.rules"
SUBSYSTEM=="usb", ATTRS{idVendor}=="1d50", ATTRS{idProduct}=="6089", MODE="0660", TAG+="uaccess"
```

## Transmit
HackRF is half-duplex: it receives or transmits, never both. `start_tx` raises `err.Busy` while receiving (and
`start_rx` while transmitting). Samples are complex64 in [-1, 1]; the transmit callback converts to int8. If `write`
falls behind, silence is sent and counted in `get_tx_stats()["underruns"]`.

```python
sdr.initialize(freq=915e6, rate=2e6, tx_gain=0)   # raise the TX gain gradually, into an antenna or load you intend
sdr.start_tx()
sdr.write(samples)        # complex64; blocks while the 0.25 s queue is full
sdr.stop_tx(drain=True)   # once all of it is sent (without drain: at once)
```
"""
from .._ext import hackrf as ext
from .._ext import utils

HackRF = utils.import_device(__name__, ".hackrf", "HackRF", ext.LIB)
Device = HackRF

_BOARDS = {0x604B: "HackRF Jawbreaker", 0x6089: "HackRF One", 0xCC15: "rad1o"}

def find():
    """[DeviceInfo] of the HackRFs attached"""
    from ..base import lifetime
    from ..devices import DeviceInfo
    from . import lib
    found = []
    devices = lib.hackrf.device_list()
    try:
        for i, (serial, board) in enumerate(zip(devices.serial_numbers, devices.usb_board_ids)):
            found.append(DeviceInfo("hackrf", _BOARDS.get(board, f"HackRF (USB id {board:#06x})"), serial, i,
                                    {"serial": serial}, {"usb_board_id": board}))
    finally:
        devices.close()
    return lifetime.name_open_units(found, Device)
