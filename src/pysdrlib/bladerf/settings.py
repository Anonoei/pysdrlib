"""Tuning values of `pysdrlib.bladerf`, a class a module (docs/contributing.md, Settings)"""

class stream:
    # libbladeRF's synchronous stream buffers, read when a stream starts (`tools/bench_stream.py` sweeps them). 128 buffers
    # of 16384 samples hold ~34 ms at 61.44 MS/s (8 MiB). 32 were too few on a bladeRF 2.0 micro (USB 3): a reader taking
    # 1.5 M samples at a time held the queue long enough to overrun them, and 15-20% of the samples at 30.72-61.44 MS/s
    # were lost with no discontinuity in the stream's timestamps (so rx_lost() can't see it; only the watchdog's rate check
    # did). Only IN_FLIGHT of them are on USB at once, so usbfs's memory limit is not involved
    BUFFERS = 128
    BUFFER_SAMPLES = 16384   # samples in each (a multiple of 1024); after a retune one holds samples from before it
    IN_FLIGHT = 16           # of them on USB at once (fewer than BUFFERS)
