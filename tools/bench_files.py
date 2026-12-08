"""Recording and reading files: `FileSink.write` (what `pysdrlib record` does, saturating) and `File.read`, per format

    python tools/bench_files.py                    # into a temporary directory (in memory where /dev/shm is)
    python tools/bench_files.py --check            # against .benchmarks/files/baseline.json

The files go to memory where it can, so the numbers are pysdrlib's encoding and copying, not a drive's.
"""
import argparse
import os
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bench  # noqa: E402

from pysdrlib.file import File, FileSink  # noqa: E402

N = 1 << 20
FORMATS = ("ci8", "cu8", "ci16", "cf16", "cf32")


def signal(n=N):
    rng = np.random.default_rng(3)
    return np.clip(rng.standard_normal(2 * n) * 0.2, -0.99, 0.99).astype(np.float32).view(np.complex64)


def best(fn, repeat):
    fn()
    t = float("inf")
    for _ in range(repeat):
        start = time.perf_counter()
        fn()
        t = min(t, time.perf_counter() - start)
    return t


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repeat", type=int, default=5)
    _bench.add_args(ap)
    args = ap.parse_args(argv)
    rec, x = _bench.Record("files"), signal()
    where = "/dev/shm" if os.path.isdir("/dev/shm") else None
    with tempfile.TemporaryDirectory(dir=where, prefix="pysdrlib-bench-") as tmp:
        for name in FORMATS:
            path = Path(tmp) / f"x.{name}"
            with FileSink(path, name, clip=True, open=True) as sink:
                write = N / best(lambda: sink.write(x), args.repeat) / 1e6
            with File(path, name) as f:
                def read():
                    f.seek(0)
                    f.read(N)
                read_rate = N / best(read, args.repeat) / 1e6
            rec.add(f"write.{name}", write, "MS/s", "higher")
            rec.add(f"read.{name}", read_rate, "MS/s", "higher")
            print(f"  {name:<5} FileSink.write {write:8.0f} MS/s   File.read {read_rate:8.0f} MS/s")
    return _bench.finish(args, rec)


if __name__ == "__main__":
    sys.exit(main())
