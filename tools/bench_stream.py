"""A radio's stream, by sample rate and by the length of the driver's USB transfers: how long a gain change takes to show,
how long a stream takes to start, whether samples are lost, and what it costs in CPU

    python tools/bench_stream.py                         # every radio attached, a few rates each, each transfer length
    python tools/bench_stream.py --device rtl_sdr        # one (a driver name, "driver@SERIAL", or a server's "host/driver")
    python tools/bench_stream.py --rates 2.4,3.2 --seconds 10 --load 8
    python tools/bench_stream.py --no-sweep              # only the rates, at the drivers' own transfer lengths
    python tools/bench_stream.py --sim                   # the simulated radio (no hardware: it has no transfers to sweep)
    python tools/bench_stream.py --save | --update-baseline | --check   # kept per machine, see tools/_bench.py

Receive only; nothing is transmitted. Each cell (a rate and a transfer length) starts the stream, then measures

  start    start_rx() until the first samples are read
  step     a gain change with flush=True until 30 ms of samples at the new gain are read: what a retune or a gain search
           pays at each step (the median of 20, at random moments)
  stale    the first millisecond of that read against the same gain once settled, worst of the 20 (and how many of them were
           3 dB or more off), where the gain moves the level 6 dB or more: samples from before the change that a flush let
           through (0 dB is none; the gain's whole step is all of them). "-": the gain didn't move the level enough here
  read     the longest `read` of 10 ms of samples (p99): how evenly the driver delivers
  lost     samples missing from the stream (gaps), and the share they are
  cpu      this process's CPU time as a share of one core (the driver's thread and the conversion included)

A driver's transfer length is what its `settings.py` says (`stream`, `transport` or `rtlsdr`), read when a stream starts
(UHD's when a radio is opened: the radio is opened again for each); this tool changes it for the run and puts it back. The
transfers each driver lets it sweep:

  rtl_sdr  seconds of samples in a USB transfer (librtlsdr's own are 55 ms at 2.4 MS/s), with about 0.6 s of them in flight
  hackrf   bytes in a receive USB transfer (pysdrlib's libhackrf patch; upstream's are 4 of 256 KiB), 1 MiB in flight
  bladerf  samples in a stream buffer (libbladeRF), about 2 M samples of them in all
  extio    USB transfers in flight (the RX-888's are 128 KiB each: 1 ms of its ADC, a length its DSP is built on)
  uhd      bytes in a receive frame (device argument `recv_frame_size`: a USB B2xx)
  others   tcpiq and udpiq take the sender's; nothing to sweep

A radio on a server ("host/driver") is measured as it is: its transfers are the server's.
"""
import argparse
import importlib
import multiprocessing
import random
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bench  # noqa: E402

import pysdrlib  # noqa: E402

CANDIDATE_RATES = (0.25, 0.5, 1, 2, 2.4, 3.2, 4, 5, 8, 10, 16, 20, 25, 30.72, 40, 50, 61.44)   # MS/s
STEP_BLOCK = 0.03      # seconds of samples read after a gain change
STEPS = 20
LOW, HIGH = 0.15, 0.85   # the gain, as a fraction of its range, that steps alternate between


@dataclass
class Knob:
    """What a driver lets this tool change: `values` (labelled by `label`), and how a value is made settings"""
    name: str
    unit: str
    values: tuple
    apply: callable             # (settings module, value) -> None
    reopen: bool = False        # read when the radio is opened, not when a stream starts


def _rtl(s, ms):
    s.rtlsdr.TRANSFER_SECONDS = ms / 1000
    s.rtlsdr.TRANSFERS = int(min(1000, max(8, 600 / ms)))

def _hackrf(s, kib):
    s.stream.RX_TRANSFER_BYTES = int(kib * 1024)
    s.stream.RX_TRANSFERS = max(2, int(1024 // kib))

def _bladerf(s, k):
    samples = int(k * 1024)
    s.stream.BUFFER_SAMPLES = samples
    s.stream.BUFFERS = max(8, 2_097_152 // samples)
    s.stream.IN_FLIGHT = max(2, min(s.stream.BUFFERS - 1, 262144 // samples))

def _extio(s, n):
    s.stream.TRANSFERS = int(n)

def _uhd(s, kib):
    s.transport.RECV_FRAME_SIZE = int(kib * 1024)

KNOBS = {
    "rtl_sdr": Knob("transfer", "ms", (1, 2, 5, 10, 20, 50), _rtl),
    "hackrf": Knob("transfer", "KiB", (16, 32, 64, 128, 256), _hackrf),
    "bladerf": Knob("buffer", "k samples", (2, 4, 8, 16, 32), _bladerf),
    "extio": Knob("in flight", "transfers", (4, 8, 16, 32, 64), _extio),
    "uhd": Knob("frame", "KiB", (2, 4, 8, 16, 32), _uhd, reopen=True),
}


def driver_of(sdr):
    """The package a radio's driver is in (a B210 is `uhd`)"""
    return type(sdr).__module__.split(".")[1]


def pick_rates(sdr, asked):
    """Receive rates [S/s] to measure: those asked for (MS/s), or the least, the default, the geometric middle and the most
    the radio can take (and keep up with), from `CANDIDATE_RATES` that its caps allow"""
    caps = sdr.caps
    ranges = caps.rx_rates or caps.rates
    top = caps.max_rate(len(sdr.rx_channels) or 1)
    fits = lambda r: any(rg.lo <= r <= rg.hi for rg in ranges) and (top is None or r <= top)
    if asked:
        return [r * 1e6 for r in asked]
    ok = [r * 1e6 for r in CANDIDATE_RATES if fits(r * 1e6)]
    if not ok:
        return [caps.default_rate] if caps.default_rate else []
    mid = min(ok, key=lambda r: abs(np.log(r) - (np.log(ok[0]) + np.log(ok[-1])) / 2))
    default = min(ok, key=lambda r: abs(np.log(r / (caps.default_rate or ok[0]))))
    return sorted({ok[0], default, mid, ok[-1]})


def busy():
    while True:
        pass


class Load:
    """`n` processes spinning, for the cells' duration"""
    def __init__(self, n):
        self.procs = [multiprocessing.Process(target=busy, daemon=True) for _ in range(n)]

    def __enter__(self):
        for p in self.procs:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self.procs:
            p.terminate()


def level(x):
    return 10 * np.log10(float(np.mean(np.abs(x) ** 2)) + 1e-20)


def cell(sdr, rate, seconds):
    """Measure one stream: {metric: value}"""
    sdr.set_rx_sample_rate(rate)
    rate = sdr.get_rx_sample_rate() or rate
    out = {"rate": rate}
    started = time.perf_counter()
    sdr.start_rx()
    try:
        sdr.read(1024, timeout=10)
        out["start_ms"] = 1e3 * (time.perf_counter() - started)
        sdr.read(int(rate * 0.3), timeout=10)   # (settled)
        # the level at each of the two gains, to know how far stale samples would be from right ones
        settled = {}
        for g in (LOW, HIGH):
            sdr.set_rx_gain(g, flush=True)
            sdr.read(int(rate * 0.05), timeout=10)
            settled[g] = level(sdr.read(int(rate * 0.02), timeout=10))
        apart = abs(settled[HIGH] - settled[LOW])
        steps, off = [], []
        for k in range(STEPS):
            g = HIGH if k % 2 == 0 else LOW
            time.sleep(random.uniform(0, 0.03))
            sdr.read(1024, timeout=10)
            t = time.perf_counter()
            sdr.set_rx_gain(g, flush=True)
            x = sdr.read(int(rate * STEP_BLOCK), timeout=10)
            steps.append(1e3 * (time.perf_counter() - t))
            off.append(abs(level(x[:max(16, int(rate * 0.001))]) - level(x[-int(rate * 0.01):])))
        out["step_ms"] = float(np.median(steps))
        out["stale_db"] = max(off) if apart >= 6 else None
        out["stale_steps"] = sum(o >= 3.0 for o in off) if apart >= 6 else None
        out["apart_db"] = apart
        n, lost, calls = int(rate * 0.01), 0, []
        cpu0, wall0 = time.process_time(), time.perf_counter()
        total = 0
        while time.perf_counter() - wall0 < seconds:
            t = time.perf_counter()
            x, meta = sdr.read(n, timeout=10, meta=True)
            calls.append(1e3 * (time.perf_counter() - t))
            lost += meta.dropped
            total += len(x)
        wall = time.perf_counter() - wall0
        out["cpu_pct"] = 100 * (time.process_time() - cpu0) / wall
        out["read_p99_ms"] = float(np.percentile(calls, 99))
        out["lost"] = lost
        out["lost_pct"] = 100 * lost / max(1, lost + total)
        out["got_rate"] = total / wall
    finally:
        try:
            sdr.stop_rx()
        except Exception:
            pass
    return out


HEAD = f"{'':>12} {'rate':>7} {'start':>7} {'step':>7} {'stale':>13} {'read p99':>9} {'lost':>9} {'cpu':>6}"

def row(label, r):
    stale = "-" if r["stale_db"] is None else f"{r['stale_db']:.1f} dB" + (f" {r['stale_steps']}/{STEPS}" if r["stale_steps"] else "")
    lost = "0" if not r["lost"] else f"{r['lost']} ({r['lost_pct']:.2g}%)"
    return (f"{label:>12} {r['rate'] / 1e6:6.3g}M {r['start_ms']:5.0f}ms {r['step_ms']:5.0f}ms {stale:>13} "
            f"{r['read_p99_ms']:7.1f}ms {lost:>9} {r['cpu_pct']:5.1f}%")


def record(rec, key, r):
    rec.add(f"{key}.start", r["start_ms"], "ms", "lower")
    rec.add(f"{key}.step", r["step_ms"], "ms", "lower")
    rec.add(f"{key}.cpu", r["cpu_pct"], "%", "lower", tol=1.0)
    rec.add(f"{key}.lost", r["lost"], "samples", "lower", tol=0)
    if r["stale_db"] is not None:
        rec.add(f"{key}.stale", r["stale_db"], "dB", "lower", tol=3.0)


def targets(args):
    """[(name, opener)] of what to measure: the radios named, or every one `find` lists"""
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
    driver = driver_of(sdr)
    knob = KNOBS.get(driver) if not args.no_sweep else None   # (a radio on a server is "remote": nothing of its to change)
    module = None
    if knob:
        module = importlib.import_module(f"pysdrlib.{driver}.settings")
        saved = {cls: dict(vars(getattr(module, cls))) for cls in dir(module) if not cls.startswith("_")
                 and isinstance(getattr(module, cls), type)}
    try:
        rates = pick_rates(sdr, args.rates)
        if not rates:
            print("  no rates to measure")
            return
        values = [None] if not knob else (args.values or list(knob.values))
        print(HEAD + (f"   ({knob.name}, {knob.unit})" if knob else "   (no transfer to sweep here)"))
        for rate in rates:
            for value in values:
                label = "" if value is None else f"{value:g}"
                if value is not None:
                    knob.apply(module, value)
                    if knob.reopen:
                        sdr.close()
                        sdr = opener()
                try:
                    with Load(args.load) if args.load else _Nothing():
                        r = cell(sdr, rate, args.seconds)
                except Exception as exc:
                    print(f"{label:>12} {rate / 1e6:6.3g}M failed: {type(exc).__name__}: {exc}")
                    try:
                        sdr.close()
                        sdr = opener()
                    except Exception:
                        return
                    continue
                print(row(label, r), flush=True)
                record(rec, f"{name}.{rate / 1e6:g}MS.{label or 'own'}", r)
    finally:
        if knob:   # (what the settings were)
            for cls, attrs in saved.items():
                for k, v in attrs.items():
                    if not k.startswith("__"):
                        setattr(getattr(module, cls), k, v)
        try:
            sdr.close()
        except Exception:
            pass


class _Nothing:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--device", action="append", help="what to measure (repeat for several); default: every radio found")
    ap.add_argument("--sim", action="store_true", help="the simulated radio")
    ap.add_argument("--rates", type=lambda s: [float(x) for x in s.split(",")], help="MS/s, comma separated")
    ap.add_argument("--values", type=lambda s: [float(x) for x in s.split(",")],
                    help="the transfer lengths to sweep, in the driver's unit (see the table's heading)")
    ap.add_argument("--no-sweep", action="store_true", help="the drivers' own transfer lengths only")
    ap.add_argument("--seconds", type=float, default=5.0, help="steady stream measured in each cell")
    ap.add_argument("--load", type=int, default=0, metavar="N", help="N processes spinning meanwhile (a busy host)")
    _bench.add_args(ap)
    args = ap.parse_args(argv)
    rec = _bench.Record("stream")
    found = targets(args)
    if not found:
        print("no radios found (pysdrlib ls); --sim measures the simulated one")
    for name, opener in found:
        measure(name, opener, args, rec)
    return _bench.finish(args, rec)


if __name__ == "__main__":
    sys.exit(main())
