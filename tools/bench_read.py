"""What one `read` costs, by block size: the Python around the one native call that fills the caller's buffer

    python tools/bench_read.py                     # read and read_into, meta off and on, 256 to 65536 samples
    python tools/bench_read.py --check             # against .benchmarks/read/baseline.json

A simulated radio streams at 20 MS/s and the ring is let fill before each timed run, which takes less than it holds,
so every read finds its samples waiting and the time is the read's own (and no producer flat out beside it). Small
blocks show the per-call overhead; large ones, the copy.
"""
import argparse
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bench  # noqa: E402

import pysdrlib  # noqa: E402

SIZES = (256, 4096, 65536)


RATE = 20e6
FILL = 0.15   # seconds the ring fills before a timed run (3M samples; a run takes at most 1M)


def per_call(sdr, fn, calls, repeat):
    t = float("inf")
    for _ in range(repeat):
        sdr.flush()
        time.sleep(FILL)
        start = time.perf_counter()
        for _ in range(calls):
            fn()
        t = min(t, (time.perf_counter() - start) / calls)
    return t


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repeat", type=int, default=5)
    _bench.add_args(ap)
    args = ap.parse_args(argv)
    rec = _bench.Record("read")
    sdr = pysdrlib.open("sim")
    sdr.initialize(freq=100e6, rate=RATE)
    sdr.start_rx()
    try:
        for n in SIZES:
            out = np.empty(n, np.complex64)
            calls = max(20, 1_000_000 // n)
            for meta in (False, True):
                tag = "meta" if meta else "plain"
                t = per_call(sdr, lambda: sdr.read_into(out, timeout=1.0, meta=meta), calls, args.repeat)
                rec.add(f"read_into.{n}.{tag}", t * 1e6, "us", "lower")
                t2 = per_call(sdr, lambda: sdr.read(n, timeout=1.0, meta=meta), calls, args.repeat)
                rec.add(f"read.{n}.{tag}", t2 * 1e6, "us", "lower")
                print(f"  {n:>6} samples, meta {'on ' if meta else 'off'}: read_into {t * 1e6:7.2f} us   read {t2 * 1e6:7.2f} us")
    finally:
        sdr.close()
    return _bench.finish(args, rec)


if __name__ == "__main__":
    sys.exit(main())
