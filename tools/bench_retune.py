"""A radio's retunes: how long a change of frequency or sample rate takes, and how much of what follows it is wrong

    python tools/bench_retune.py                      # every radio attached, at its own sample rate
    python tools/bench_retune.py --device hackrf      # one (a driver name, "driver@SERIAL", or a server's "host/driver")
    python tools/bench_retune.py --rate 10            # the sample rate [MS/s] the frequency hops are measured at
    python tools/bench_retune.py --steps 40
    python tools/bench_retune.py --sim                # the simulated radio
    python tools/bench_retune.py --save | --update-baseline | --check   # kept per machine, see tools/_bench.py

Receive only; nothing is transmitted. Each frequency hop alternates between two frequencies (`HOPS`, the ones the radio
tunes), a random moment apart, and reports

  call     `set_rx_freq(flush=False)` itself: how long the program waits to be told it is done
  settle   from the call's return until the level of every millisecond after is within 3 dB of where it ends (the median of the
           steps where there was one, and the worst): how long the radio takes to show the new frequency. "-": the level
           never left where it ended, so a settling time can't be seen in it (a hop between two equal bands)
  flush    (the line above the table) what the radio declares it discards (`caps.retune_samples` and `retune_settle`) as
           a time at this rate, for comparison: less than `settle` leaks samples from the old frequency (or its
           transient); much more waits for nothing
  step     `set_rx_freq(flush=True)` until 30 ms of samples at the new frequency are read: what a sweep pays per hop
  leak     of those flushed steps, the first millisecond against the last 10 ms of the read: how far off (worst, and in how
           many steps 3 dB or more) the samples the flush let through were, where `settle` saw the level change: what the
           declared discard misses. "-": the level didn't change here, so nothing to compare

and then the sample rate: `rate` is `set_rx_sample_rate` to another rate while receiving (the time to the next samples at
the new rate; "-": the radio refuses to change it while streaming), `restart` is stop, change, start and the first read.
`stop` is `stop_rx` alone.

`sweep` is `Device.sweep`: `--sweep-steps` frequencies, `--count` samples at each, both contiguous (steps of 80% of the
rate, as `sweep` takes by default: `MHz/s` is the spectrum it covers a second) and 20 MHz apart across the bands. `per
step` is what a step costs, against `ideal`, the time its samples take to arrive: the rest is the retune.
"""
import argparse
import random
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bench  # noqa: E402

import pysdrlib  # noqa: E402

HOPS = {   # name: (a, b) Hz: the same synthesizer band, a far hop, one that crosses a radio's tuner bands
    "1 MHz": (100.0e6, 101.0e6),
    "20 MHz": (100.0e6, 120.0e6),
    "far": (100.0e6, 900.0e6),
    "2.4 GHz": (900.0e6, 2400.0e6),
}
LOOK = 0.15        # seconds read after an unflushed retune to see it settle
BLOCK = 0.001      # seconds a level is taken over
STEP_BLOCK = 0.03
STEPS = 20


def tunes(sdr, freq):
    return any(freq in r for r in sdr.get_rx_freq_range())


def blocks(x, size):
    n = len(x) // size * size
    return 10 * np.log10(np.mean(np.abs(x[:n].reshape(-1, size)) ** 2, axis=1) + 1e-20)


def settle_ms(x, rate):
    """Milliseconds from the start of `x` until its level stays within 3 dB of where it ends; None if it never left"""
    size = max(16, int(rate * BLOCK))
    lv = blocks(x, size)
    final = np.median(lv[-30:])
    off = np.abs(lv - final) >= 3.0
    if not off.any():
        return None
    return (np.nonzero(off)[0][-1] + 1) * size / rate * 1e3


def hop(sdr, rate, a, b, steps):
    """One pair of frequencies: {metric: value}"""
    calls, settles, flushed, off = [], [], [], []
    for k in range(steps * 2):
        f = b if k % 2 == 0 else a
        time.sleep(random.uniform(0, 0.03))
        sdr.read(1024, timeout=10)
        t = time.perf_counter()
        sdr.set_rx_freq(f, flush=False)
        call = 1e3 * (time.perf_counter() - t)
        x = sdr.read(int(rate * LOOK), timeout=10)
        if k >= 2:   # (the first two settle the radio at both)
            calls.append(call)
            settles.append(settle_ms(x, rate))
    for k in range(steps):
        f = b if k % 2 == 0 else a
        time.sleep(random.uniform(0, 0.03))
        sdr.read(1024, timeout=10)
        t = time.perf_counter()
        sdr.set_rx_freq(f, flush=True)
        x = sdr.read(int(rate * STEP_BLOCK), timeout=10)
        flushed.append(1e3 * (time.perf_counter() - t))
        head, tail = max(16, int(rate * BLOCK)), int(rate * 0.01)
        off.append(abs(10 * np.log10(np.mean(np.abs(x[:head]) ** 2) + 1e-20)
                       - 10 * np.log10(np.mean(np.abs(x[-tail:]) ** 2) + 1e-20)))
    seen = [s for s in settles if s is not None]
    return {"call_ms": float(np.median(calls)), "step_ms": float(np.median(flushed)),
            "settle_ms": float(np.median(seen)) if seen else None,
            "settle_max_ms": max(seen) if seen else None, "seen": len(seen), "of": len(settles),
            "leak_db": max(off) if seen else None, "leaks": sum(o >= 3.0 for o in off) if seen else None, "steps": len(off)}


def declared_ms(sdr, rate):
    caps = sdr.caps
    return 1e3 * (caps.retune_samples / rate + caps.retune_settle)


def rate_change(sdr, rate, other):
    """Time to samples at another rate, while receiving and through a restart: {metric: value or None}"""
    out = {"rate_ms": None, "restart_ms": None, "stop_ms": None}
    try:
        t = time.perf_counter()
        sdr.set_rx_sample_rate(other, flush=True)
        sdr.read(1024, timeout=10)
        out["rate_ms"] = 1e3 * (time.perf_counter() - t)
        sdr.set_rx_sample_rate(rate, flush=True)
        sdr.read(1024, timeout=10)
    except Exception:
        out["rate_ms"] = None
        try:
            sdr.stop_rx()
            sdr.set_rx_sample_rate(rate)
            sdr.start_rx()
            sdr.read(1024, timeout=10)
        except Exception:
            pass
    restarts = []
    for r in (other, rate, other, rate):
        t = time.perf_counter()
        sdr.stop_rx()
        stopped = time.perf_counter()
        sdr.set_rx_sample_rate(r)
        sdr.start_rx()
        sdr.read(1024, timeout=10)
        restarts.append(1e3 * (time.perf_counter() - t))
        out["stop_ms"] = 1e3 * (stopped - t) if out["stop_ms"] is None else min(out["stop_ms"], 1e3 * (stopped - t))
    out["restart_ms"] = float(np.median(restarts))
    return out


def sweep_cell(sdr, rate, freqs, count, repeats=2):
    """`Device.sweep` over `freqs`, `count` samples at each: seconds per sweep (the best of `repeats`)"""
    best = None
    for _ in range(repeats):
        t = time.perf_counter()
        n = sum(1 for _ in sdr.sweep(list(freqs), count=count, timeout=10))
        took = time.perf_counter() - t
        best = took if best is None else min(best, took)
    return {"seconds": best, "steps": n, "ms_step": 1e3 * best / n, "ideal_ms": 1e3 * count / rate, "mhz_s": None}


def sweeps(sdr, rate, count, steps):
    """[(label, result)]: a contiguous sweep (steps of 80% of the rate, as `sweep` defaults to) and one across the
    bands (steps of 20 MHz) from 100 MHz, as many as the radio tunes"""
    out = []
    contiguous = [100e6 + 0.8 * rate * i for i in range(steps)]
    wide = [100e6 + 20e6 * i for i in range(steps)]
    for label, freqs in (("contiguous", contiguous), ("20 MHz steps", wide)):
        freqs = [f for f in freqs if tunes(sdr, f)]
        if len(freqs) < 4:
            continue
        r = sweep_cell(sdr, rate, freqs, count)
        r["mhz_s"] = (freqs[-1] - freqs[0] + 0.8 * rate) / 1e6 / r["seconds"] if label == "contiguous" else None
        out.append((label, r))
    return out


def other_rate(sdr, rate):
    caps = sdr.caps
    ranges = caps.rx_rates or caps.rates
    top = caps.max_rate(len(sdr.rx_channels) or 1)
    for r in (rate / 2, rate * 2, rate / 4, rate * 0.8):
        if any(rg.lo <= r <= rg.hi for rg in ranges) and (top is None or r <= top):
            return r
    return None


def fmt(v, unit="ms"):
    return "-" if v is None else f"{v:.0f}{unit}"


def targets(args):
    if args.sim:
        return [("sim", lambda: pysdrlib.open("sim", realtime=True))]
    if args.device:
        return [(d, lambda d=d: pysdrlib.open(d)) for d in args.device]
    found = [info for info in pysdrlib.find() if info.driver != "sim"]
    return [(f"{info.driver}@{info.serial}" if info.serial else info.driver, info.open) for info in found]


def measure(name, opener, args, rec):
    print(f"\n{name}")
    try:
        sdr = opener()
    except Exception as exc:
        print(f"  not opened: {exc}")
        return
    try:
        rate = args.rate * 1e6 if args.rate else (sdr.caps.default_rate or 2e6)
        sdr.set_rx_sample_rate(rate)
        rate = sdr.get_rx_sample_rate() or rate
        sdr.start_rx()
        try:
            sdr.set_rx_freq(HOPS["1 MHz"][0], flush=True)
            sdr.read(int(rate * 0.3), timeout=10)
            print(f"  at {rate / 1e6:g} MS/s, the radio discards {declared_ms(sdr, rate):.0f} ms after a retune")
            print(f"  {'hop':>8} {'call':>7} {'settle':>14} {'step':>7} {'leak':>14}")
            for label, (a, b) in HOPS.items():
                if not (tunes(sdr, a) and tunes(sdr, b)):
                    continue
                try:
                    r = hop(sdr, rate, a, b, args.steps)
                except Exception as exc:
                    print(f"  {label:>8} failed: {type(exc).__name__}: {exc}")
                    continue
                settle = "-" if r["settle_ms"] is None else f"{r['settle_ms']:.0f} (max {r['settle_max_ms']:.0f}) ms"
                leak = "-" if r["leak_db"] is None else f"{r['leak_db']:.1f} dB {r['leaks']}/{r['steps']}"
                print(f"  {label:>8} {fmt(r['call_ms']):>7} {settle:>14} {fmt(r['step_ms']):>7} {leak:>14}   "
                      f"(a change of level in {r['seen']} of {r['of']})", flush=True)
                key = f"{name}.{label}"
                rec.add(f"{key}.call", r["call_ms"], "ms", "lower")
                rec.add(f"{key}.step", r["step_ms"], "ms", "lower")
                if r["settle_ms"] is not None:
                    rec.add(f"{key}.settle", r["settle_ms"], "ms", "lower", tol=3.0)
                    rec.add(f"{key}.leaks", r["leaks"], "steps", "lower", tol=2)
            if args.sweep_steps:
                sdr.stop_rx()
                print(f"  {'sweep':>12} {'steps':>6} {'total':>8} {'per step':>9} {'ideal':>7} {'MHz/s':>7}"
                      f"   ({args.count} samples a step)")
                for label, r in sweeps(sdr, rate, args.count, args.sweep_steps):
                    mhz = "" if r["mhz_s"] is None else f"{r['mhz_s']:.0f}"
                    print(f"  {label:>12} {r['steps']:>6} {r['seconds']:6.2f} s {r['ms_step']:7.0f}ms {r['ideal_ms']:5.1f}ms {mhz:>7}",
                          flush=True)
                    rec.add(f"{name}.sweep.{label}", r["ms_step"], "ms", "lower")
                sdr.start_rx()
                sdr.read(int(rate * 0.1), timeout=10)
            other = other_rate(sdr, rate)
            if other:
                r = rate_change(sdr, rate, other)
                print(f"  rate {rate / 1e6:g} <-> {other / 1e6:g} MS/s: running {fmt(r['rate_ms'])}, "
                      f"restart {fmt(r['restart_ms'])}, stop {fmt(r['stop_ms'])}")
                for k in ("rate_ms", "restart_ms", "stop_ms"):
                    if r[k] is not None:
                        rec.add(f"{name}.{k[:-3]}", r[k], "ms", "lower")
        finally:
            try:
                sdr.stop_rx()
            except Exception:
                pass
    finally:
        try:
            sdr.close()
        except Exception:
            pass


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--device", action="append", help="what to measure (repeat for several); default: every radio found")
    ap.add_argument("--sim", action="store_true", help="the simulated radio")
    ap.add_argument("--rate", type=float, help="MS/s the hops are measured at (default: the radio's own)")
    ap.add_argument("--steps", type=int, default=STEPS, help="hops each way per pair of frequencies")
    ap.add_argument("--sweep-steps", type=int, default=30, help="frequencies in each `sweep` measured (0: none)")
    ap.add_argument("--count", type=int, default=16384, help="samples `sweep` takes at each frequency")
    _bench.add_args(ap)
    args = ap.parse_args(argv)
    rec = _bench.Record("retune")
    found = targets(args)
    if not found:
        print("no radios found (pysdrlib ls); --sim measures the simulated one")
    for name, opener in found:
        measure(name, opener, args, rec)
    return _bench.finish(args, rec)


if __name__ == "__main__":
    sys.exit(main())
