"""How long pysdrlib takes to start: `import pysdrlib`, the `pysdrlib` command, and opening a radio (cold, in a new
process; warm, again in the same one)

    python tools/bench_open.py
    python tools/bench_open.py --check
"""
import argparse
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bench  # noqa: E402

COLD = {   # name: the interpreter's arguments
    "import": ["-c", "import pysdrlib"],
    "open_sim": ["-c", "import pysdrlib; pysdrlib.open('sim').close()"],
    "find": ["-c", "import pysdrlib; pysdrlib.find()"],
    "cli_help": ["-m", "pysdrlib", "--help"],
}


def cold(argv, repeat):
    """Seconds a new interpreter takes to run `argv`, less one that runs nothing (best of `repeat`)"""
    def run(argv):
        start = time.perf_counter()
        subprocess.run([sys.executable, *argv], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return time.perf_counter() - start
    empty = min(run(["-c", "pass"]) for _ in range(repeat))
    return min(run(argv) for _ in range(repeat)) - empty


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repeat", type=int, default=5)
    _bench.add_args(ap)
    args = ap.parse_args(argv)
    rec = _bench.Record("open")
    for name, argv in COLD.items():
        t = cold(argv, args.repeat)
        rec.add(f"cold.{name}", t * 1e3, "ms", "lower")
        print(f"  cold {name:<10} {t * 1e3:7.1f} ms")
    import pysdrlib
    pysdrlib.open("sim").close()
    t = float("inf")
    for _ in range(args.repeat):
        start = time.perf_counter()
        pysdrlib.open("sim").close()
        t = min(t, time.perf_counter() - start)
    rec.add("warm.open_sim", t * 1e3, "ms", "lower")
    print(f"  warm open_sim   {t * 1e3:7.1f} ms")
    return _bench.finish(args, rec)


if __name__ == "__main__":
    sys.exit(main())
