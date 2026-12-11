"""Tuning values of `pysdrlib.uhd`, a class a module (docs/contributing.md, Settings)"""

class transport:
    # UHD's receive frames over USB (a B2xx), asked for as device arguments when a radio is opened, unless the arguments
    # name them already. None: UHD's own (16 KiB frames, 16 or 32 of them: see its USB transport). `tools/bench_stream.py`
    # sweeps them
    RECV_FRAME_SIZE = None   # bytes in each
    NUM_RECV_FRAMES = None   # in flight
