"""`pysdrlib bench`: how fast this machine converts samples and records them. Nothing is saved or changed

    pysdrlib bench                     # both, recording to the current directory
    pysdrlib bench formats             # each sample format into and out of complex64 (what a driver and a server do)
    pysdrlib bench storage --path DIR  # the drive under DIR, and how fast `pysdrlib record` can write each format there

A recording keeps up while the radio's rate is under what both its format's encoding and the drive manage: the last
table says that rate for each format. The repository's own benchmarks (tools/bench_*.py) keep baselines and catch
regressions; this is the user's question, "will it keep up here?". A program's own report can call `formats`,
`storage` and `recording` (each says a line per result through `say`, and returns them).
"""
import os
import tempfile
import time
from pathlib import Path

from . import settings

FORMATS = ("ci8", "cu8", "ci16", "ci32", "cf16", "cf32")


def _best(fn, repeat=None):
    repeat = settings.bench.REPEAT if repeat is None else repeat
    fn()   # (first call: buffers, caches)
    best = float("inf")
    for _ in range(repeat):
        t = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - t)
    return best


def _noise(n):
    import numpy as np
    rng = np.random.default_rng(3)
    x = np.clip(rng.standard_normal(2 * n) * 0.2, -0.99, 0.99).astype(np.float32)   # (in range: nothing clips)
    return x.view(np.complex64)


def formats(say=print, size=1 << 20, names=FORMATS) -> dict:
    """Each format of `names` (`sample_format`'s) into and out of complex64: {format: {"bytes" (a sample), "read",
    "write" (Msamples/s)}}"""
    from .base.convert import sample_format
    x = _noise(size)
    out = {}
    for name in names:
        f = sample_format(name)
        raw = f.from_complex64(x)
        read, write = _best(lambda: f.to_complex64(raw)), _best(lambda: f.from_complex64(x))
        out[name] = {"bytes": f.bytes_per_sample, "read": round(size / read / 1e6), "write": round(size / write / 1e6)}
        say(f"  {name:<5} {f.bytes_per_sample:>2} B/sample   into complex64 {out[name]['read']:>6} MS/s   "
            f"from complex64 {out[name]['write']:>6} MS/s")
    return out


def storage(directory, say=print, size=1 << 28) -> dict:
    """Write then read a file of `size` bytes in `directory`: {"directory", "write", "read" (MB/s), "cached": the read
    may have come from memory}"""
    import numpy as np
    f = Path(directory) / f".pysdrlib-bench-{os.getpid()}"
    block = np.random.default_rng(0).integers(0, 255, 1 << 22, np.uint8).tobytes()
    count = max(1, size // len(block))
    try:
        t = time.perf_counter()
        with open(f, "wb", buffering=0) as out:
            for _ in range(count):
                out.write(block)
            os.fsync(out.fileno())
        write = count * len(block) / (time.perf_counter() - t) / 1e6
        cached = True
        with open(f, "rb", buffering=0) as src:
            if hasattr(os, "posix_fadvise"):   # (drop it from the page cache, so the drive is read)
                os.posix_fadvise(src.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                cached = False
            t = time.perf_counter()
            while src.read(len(block)):
                pass
            read = count * len(block) / (time.perf_counter() - t) / 1e6
    finally:
        f.unlink(missing_ok=True)
    say(f"  {directory}: writes {write:.0f} MB/s, reads {read:.0f} MB/s" + (" (maybe from memory)" if cached else ""))
    return {"directory": str(directory), "write": round(write), "read": round(read), "cached": cached}


def recording(directory, drive_mb_s, say=print, size=1 << 20, names=FORMATS) -> dict:
    """What `pysdrlib record` sustains in each format to `directory`: {format: {"encode" (MS/s through FileSink, as
    record writes, saturating), "drive" (MS/s the drive takes), "rate" (the lesser)}}"""
    from .file import FileSink
    x = _noise(size)
    out = {}
    with tempfile.TemporaryDirectory(dir=directory, prefix=".pysdrlib-bench-") as tmp:
        for name in names:
            path = Path(tmp) / f"bench.{name}"
            with FileSink(path, name, clip=True, open=True) as sink:
                encode = size / _best(lambda: sink.write(x)) / 1e6
                per = sink.fmt.bytes
            drive = drive_mb_s / per
            out[name] = {"encode": round(encode), "drive": round(drive), "rate": round(min(encode, drive))}
            say(f"  {name:<5} up to {out[name]['rate']:>6} MS/s   (encoding {out[name]['encode']} MS/s, "
                f"drive {out[name]['drive']} MS/s)")
    return out


def add_arguments(sub):
    """Add the `bench` command to the `pysdrlib` command's subparsers"""
    p = sub.add_parser("bench", help="how fast this machine converts samples and records them",
                       description=__doc__.split("\n\n")[0])
    p.add_argument("what", nargs="?", choices=["formats", "storage"], help="(default: both)")
    p.add_argument("--path", default=".", help="storage: the directory to measure (default: here)")


def run(args) -> int:
    """`pysdrlib bench`: 0"""
    if args.what in (None, "formats"):
        print("Sample formats (C++ conversion, one core):")
        formats()
    if args.what in (None, "storage"):
        print("Storage:")
        try:
            drive = storage(args.path)
            print(f"Recording to {args.path} (`pysdrlib record -f FORMAT`), the most a radio's rate may be:")
            recording(args.path, drive["write"])
        except OSError as e:   # (no such directory, not writable, full)
            raise SystemExit(f"error: cannot measure {args.path}: {e}")
    return 0
