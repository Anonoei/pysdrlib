"""Tuning values of `pysdrlib.base`, a class a module (docs/contributing.md, Settings)"""

class device:
    READ_SLICE = 0.1         # seconds a read or write waits at a time, between checks on the stream (stalls, stop_rx, stop_tx)
    ALIGNED_BLOCK = 1 << 16  # the most samples a read of several channels takes of one before turning to the next

class lifetime:
    CLOSE_ON_SIGNAL = 10.0   # seconds closing may take after a signal, before the process ends anyway

class tx:
    CHUNK = 16384            # samples a multi-channel write queues per channel at a time (so no channel's queue starves another)
    STALL = 1.0              # seconds a write's queue may take nothing before it is stalled, for a device with no `stall_timeout`
    BLOCK = 1 << 17          # the most samples a transmit queue may take in one piece (a remote device's blocks)

class io:
    BUSY_SECONDS = 1.0       # how long `retry_busy` waits for another process to let go of a file

class station:
    GAIN_SLACK = 0.05        # dB two gains may differ and still be the same one (a level calibration's point)
