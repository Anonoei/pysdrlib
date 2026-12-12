"""Tuning values of `pysdrlib.extio`, a class a module (docs/contributing.md, Settings)"""

class stream:
    # The RX-888's USB transfers are 128 KiB each (1 ms of the ADC's 64 MS/s: a length the DDC's blocks are built on, left
    # alone), and this many are in flight at once, read when a stream starts (the libusb handler's; a Windows build
    # has a queue of its own). `tools/bench_stream.py` sweeps it
    TRANSFERS = 16
