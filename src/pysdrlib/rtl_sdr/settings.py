"""Tuning values of `pysdrlib.rtl_sdr`, a class a module (docs/contributing.md, Settings)"""

class rtlsdr:
    # The USB transfers a stream asks librtlsdr for (its own are 256 KiB: 55 ms at 2.4 MS/s, and a change takes two of
    # them to show). Measured on a Blog V4 at 2.4 MS/s (`tools/bench_stream.py`): a flushed gain step takes 86 ms at
    # 5 ms, 99 at 10, 190 at 55; below 5 ms it gains 3 ms for over half as much CPU again. Read when receiving starts
    TRANSFER_SECONDS = 0.005   # about this much of the stream in each
    TRANSFERS = 128            # in flight at once: with that many, 0.6 s of buffering
