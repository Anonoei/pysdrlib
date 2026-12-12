"""Tuning values of `pysdrlib.hackrf`, a class a module (docs/contributing.md, Settings)"""

class stream:
    # libhackrf's USB transfers, read when a stream starts (pysdrlib's libhackrf has hackrf_set_transfer_queue; upstream's
    # are 4 of 262144 bytes: 13 ms of samples at 10 MS/s, and a gain change or a retune takes one of them to show).
    # Measured on a HackRF One through Windows (`tools/bench_stream.py`, a flushed gain step at 2.4 MS/s): 91 ms with
    # upstream's, 46 at 32 KiB, 40 at 16 KiB, with no samples lost and no more CPU (a little more at 20 MS/s: 4% of a
    # core at 32 KiB, 6% at 16). Receive
    RX_TRANSFER_BYTES = 32768   # in each (a multiple of 512)
    RX_TRANSFERS = 32           # in flight at once: 1 MiB, as upstream's
    # Transmit keeps upstream's: not measured
    TX_TRANSFER_BYTES = 262144
    TX_TRANSFERS = 4
