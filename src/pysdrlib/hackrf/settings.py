"""Tuning values of `pysdrlib.hackrf`, a class a module (docs/contributing.md, Settings)"""

class stream:
    # libhackrf's USB transfers, read when a stream starts (pysdrlib's libhackrf has hackrf_set_transfer_queue; upstream's
    # are 4 of 262144 bytes: 13 ms of samples at 10 MS/s, and a retune or a gain change takes one of them to show).
    # `tools/bench_stream.py` sweeps them
    TRANSFERS = 4              # in flight at once
    TRANSFER_BYTES = 262144    # in each (a multiple of 512)
