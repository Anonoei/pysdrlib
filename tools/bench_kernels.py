"""The C++ sample conversions (`pysdrlib.base.convert`, what every driver, `File`, `FileSink` and a server run): each
format into and out of complex64, its time, and a hash of what it gives

    python tools/bench_kernels.py                     # time every conversion (best of --repeat)
    python tools/bench_kernels.py --update-baseline   # keep this machine's times and hashes (.benchmarks/kernels/)
    python tools/bench_kernels.py --check             # exit 1 on a slower conversion or a changed output
    python tools/bench_kernels.py int12 packed        # the cases whose names hold one of these

A hash is of the output bytes, so it says a change of the C++ kept every bit. Hashes are kept per vector level
(`_samples.simd()`, PYSDRLIB_SIMD picks it), in hashes-<level>.json: every level must give the same bits, so a level's
first run also checks against the others'. --no-time only hashes.
"""
import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bench  # noqa: E402

from pysdrlib.base import convert  # noqa: E402

N = 1 << 20
FORMATS = ("INT8", "UINT8", "INT16", "INT12", "INT12_PACKED", "INT4_PACKED", "FLOAT16", "FLOAT32")


def signal(n=N, seed=0):
    """complex64 inside full scale, with every value an integer format can hold, the edges and a few past them"""
    rng = np.random.default_rng(seed)
    x = rng.uniform(-1.0, 1.0, 2 * n).astype(np.float32)
    x[:8] = [1.0, -1.0, 1.5, -1.5, 0.0, -0.0, 0.99999, -0.99999]   # (saturation and signed zero)
    return x.view(np.complex64)


def cases():
    """{name: (call, what to hash)}"""
    x = signal()
    out = {}
    for name in FORMATS:
        fmt = getattr(convert, name)
        raw = fmt.from_complex64(x)
        out[f"{name.lower()}.decode"] = (lambda fmt=fmt, raw=raw: fmt.to_complex64(raw), N)
        out[f"{name.lower()}.encode"] = (lambda fmt=fmt: fmt.from_complex64(x), N)
    return out


def best(fn, repeat):
    fn()
    t = float("inf")
    for _ in range(repeat):
        start = time.perf_counter()
        fn()
        t = min(t, time.perf_counter() - start)
    return t


def digest(value) -> str:
    return hashlib.sha256(np.ascontiguousarray(value).view(np.uint8).tobytes()).hexdigest()[:16]


def level() -> str:
    """The vector level the conversions run at ("default" for a build that doesn't say)"""
    from pysdrlib.base.lib import samples
    simd = getattr(samples, "simd", None)
    return simd() if callable(simd) else "default"


def check_hashes(hashes, args) -> int:
    """Compare with the hashes kept for this level (and the others'): 1 if an output changed"""
    where = _bench.DIR / "kernels"
    mine = where / f"hashes-{level()}.json"
    if args.update_baseline or (args.check and not mine.exists()):
        where.mkdir(parents=True, exist_ok=True)
        mine.write_text(json.dumps(hashes, indent=1, sort_keys=True))
    bad = 0
    for path in sorted(where.glob("hashes-*.json")):
        kept = json.loads(path.read_text())
        for name, h in hashes.items():
            if name in kept and kept[name] != h:
                print(f"  CHANGED {name}: {kept[name]} in {path.name}, {h} now")
                bad += 1
    return 1 if bad and (args.check or args.compare) else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("only", nargs="*", help="the cases whose names hold one of these")
    ap.add_argument("--repeat", type=int, default=7)
    ap.add_argument("--no-time", action="store_true", help="only hash")
    _bench.add_args(ap)
    args = ap.parse_args(argv)
    rec, hashes = _bench.Record("kernels"), {}
    print(f"conversions, {N:,} samples, vector level {level()}")
    for name, (fn, items) in cases().items():
        if args.only and not any(o in name for o in args.only):
            continue
        hashes[name] = digest(fn())
        if args.no_time:
            continue
        t = best(fn, args.repeat)
        rec.add(name, items / t / 1e6, "MS/s", "higher")
        print(f"  {name:<22} {items / t / 1e6:9.0f} MS/s   {hashes[name]}")
    changed = check_hashes(hashes, args)
    return max(_bench.finish(args, rec) if not args.no_time else 0, changed)


if __name__ == "__main__":
    sys.exit(main())
