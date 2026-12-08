"""The overhead pysdrlib adds on the sample path (driver callback, conversion, ring, `get_samples`), against raw numpy

    python tools/bench_overhead.py                     # every benchmark (~40 s; --quick ~7 s, noisier)
    python tools/bench_overhead.py --hardware          # also stream from every supported SDR that is plugged in
    python tools/bench_overhead.py --hardware rtl_sdr  # ONLY the hardware benchmarks, for the named devices
    python tools/bench_overhead.py --group convert --name buffer.update
    python tools/bench_overhead.py --update-baseline   # .benchmarks/overhead/baseline.json (tools/_bench.py)
    python tools/bench_overhead.py --quick --check     # exit 1 on a regression


Time benchmarks report best-of-N seconds per call (min is the most stable statistic on a busy
machine), and, where a bare-numpy equivalent exists, a "floor" so you get an overhead ratio.
Gauge benchmarks report a value from a longer scenario (e.g. dropped samples in a 20 MS/s stream).

Everything except the `hardware` group uses the simulated device (pysdrlib.sim), no hardware.
The `hardware` group streams from whichever supported devices are plugged in (see HARDWARE).
"""
import argparse
import gc
import io
import sys
import platform
import statistics
import subprocess
import time
import warnings
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

import numpy as np
from pathlib import Path
from pysdrlib import units

N = 131072            # complex samples in one HackRF USB transfer (256 KiB)
MAX_RATE = 20e6       # HackRF's maximum sample rate; the headline "can we keep up" yardstick
SCHEMA = 1


@dataclass
class Case:
    fn: Callable
    floor: Optional[Callable] = None   # bare-numpy equivalent of fn
    items: Optional[int] = None        # samples processed per call -> throughput


@dataclass
class Spec:
    name: str
    group: str
    factory: Callable
    kind: str = "time"                 # "time" -> Case, "gauges" -> {suffix: Gauge}
    slow: bool = False                 # skipped by --quick
    hardware: bool = False
    device: Optional[str] = None       # the pysdrlib device package a hardware benchmark needs


@dataclass
class Gauge:
    value: float
    unit: str = ""
    lower_is_better: bool = True
    abs_tol: float = 0.0               # ignore changes smaller than this when comparing


REGISTRY: dict = {}


def bench(name, group, **kw):
    def deco(factory):
        REGISTRY[name] = Spec(name, group, factory, **kw)
        return factory
    return deco


# ------------------------------------------------------------------ harness
def _time(fn, number):
    gc.collect()
    gc.disable()
    try:
        t0 = time.perf_counter()
        for _ in range(number):
            fn()
        return time.perf_counter() - t0
    finally:
        gc.enable()


def measure(fn, repeat=7, min_time=0.1):
    """Seconds per call: (best, median, loops per timing)"""
    fn()
    number = 1
    while _time(fn, number) < min_time and number < (1 << 22):
        number *= 2
    times = [_time(fn, number) / number for _ in range(repeat)]
    return min(times), statistics.median(times), number


def _entry_time(case: Case, repeat, min_time):
    best, median, number = measure(case.fn, repeat, min_time)
    entry = {"kind": "time", "best": best, "median": median, "loops": number}
    if case.floor is not None:
        floor, _, _ = measure(case.floor, repeat, min_time)
        entry.update(floor=floor, overhead_x=best / floor, overhead_us=(best - floor) * 1e6)
    if case.items:
        entry.update(items=case.items, msps=case.items / best / 1e6, realtime_x=case.items / best / MAX_RATE)
    return entry


def run(names=None, groups=None, quick=False, hardware=False, only_hardware=False, log=lambda *_: None):
    """Run benchmarks, return the results dict (see `meta()` for the header).

    hardware:      False: none. True: the devices that are plugged in (see `attached`). Or a list of
                   device package names (e.g. ["rtl_sdr"]) to benchmark whether or not they are detected.
    only_hardware: run only the hardware benchmarks
    """
    repeat, min_time = (3, 0.02) if quick else (7, 0.1)
    devices = _devices(hardware)
    results = {}
    for spec in REGISTRY.values():
        if names and spec.name not in names:
            continue
        if groups and spec.group not in groups:
            continue
        if (quick and spec.slow) or (spec.hardware and spec.device not in devices):
            continue
        if only_hardware and not spec.hardware:
            continue
        try:
            made = spec.factory(quick)
        except _Skip as exc:
            log(f"  skip  {spec.name}: {exc}")
            continue
        if spec.kind == "time":
            results[spec.name] = _entry_time(made, repeat, min_time)
            results[spec.name]["group"] = spec.group
            log(format_row(spec.name, results[spec.name]))
        else:
            for suffix, g in made.items():
                name = f"{spec.name}.{suffix}"
                results[name] = {"kind": "gauge", "group": spec.group, "value": g.value, "unit": g.unit,
                                 "lower_is_better": g.lower_is_better, "abs_tol": g.abs_tol}
                log(format_row(name, results[name]))
    return {"meta": meta(quick, sorted(devices)), "results": results}


class _Skip(Exception):
    pass


def _devices(hardware):
    """Device package names to benchmark for a `hardware` argument of run()"""
    if not hardware:
        return set()
    if hardware is True:
        return set(attached())
    return set(hardware)


def meta(quick, hardware):
    def git(*args):
        try:
            return subprocess.check_output(["git", *args], text=True, stderr=subprocess.DEVNULL,
                                           cwd=Path(__file__).parent).strip()
        except (OSError, subprocess.CalledProcessError):
            return None
    cpu = platform.processor()
    try:
        with Path("/proc/cpuinfo").open() as f:
            cpu = next(l.split(":", 1)[1].strip() for l in f if l.startswith("model name"))
    except (OSError, StopIteration):
        pass
    import pysdrlib
    return {
        "schema": SCHEMA, "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "commit": git("rev-parse", "--short", "HEAD"), "dirty": bool(git("status", "--porcelain", "--untracked-files=no")),
        "pysdrlib": pysdrlib.__version__, "python": platform.python_version(), "numpy": np.__version__,
        "machine": platform.machine(), "cpu": cpu, "quick": quick, "hardware": hardware,
    }


# ------------------------------------------------------------------ reporting / comparing
def _fmt_time(s):
    return f"{s * 1e6:9.1f} us" if s < 1e-3 else f"{s * 1e3:9.2f} ms"


def format_row(name, e):
    if e["kind"] == "gauge":
        return f"  {name:<34}{e['value']:>12.4g} {e['unit']}"
    extra = ""
    if "overhead_x" in e:
        extra += f"  floor {_fmt_time(e['floor'])}  x{e['overhead_x']:.2f}"
    if "msps" in e:
        extra += f"  {e['msps']:8.1f} MS/s ({e['realtime_x']:.1f}x 20 MS/s)"
    return f"  {name:<34}{_fmt_time(e['best'])}{extra}"


def compare(base, cur, threshold=0.25, min_abs_us=5.0):
    """Rows (name, status, base, cur, change) for benchmarks present in both.
    status: "regression" | "improvement" | "ok". A time must also move by > min_abs_us to count."""
    rows = []
    for name, c in cur["results"].items():
        b = base["results"].get(name)
        if b is None or b["kind"] != c["kind"]:
            continue
        if c["kind"] == "time":
            bv, cv, worse = b["best"], c["best"], c["best"] > b["best"]
            noise = abs(cv - bv) * 1e6 <= min_abs_us
        else:
            bv, cv = b["value"], c["value"]
            lower = c["lower_is_better"]
            worse = cv > bv if lower else cv < bv
            noise = abs(cv - bv) <= c.get("abs_tol", 0.0)
        change = (cv - bv) / bv if bv else (0.0 if cv == bv else float("inf"))
        if noise or abs(change) <= threshold:
            status = "ok"
        else:
            status = "regression" if worse else "improvement"
        rows.append((name, status, bv, cv, change))
    return rows


# ------------------------------------------------------------------ benchmarks: buffer
def _block(n=N, seed=0):
    rng = np.random.default_rng(seed)
    return rng.standard_normal(2 * n).astype(np.float32).view(np.complex64)


@bench("buffer.update", "buffer")
def _(quick):
    from pysdrlib.base.lib import samples
    block, buf = _block(), samples.Ring()
    buf.reset(4 * N)   # fills within a few calls: this measures the steady, full-ring state
    dst = np.empty(N, np.complex64)
    return Case(lambda: buf.update(block), lambda: np.copyto(dst, block), items=N)


@bench("buffer.update_read", "buffer")
def _(quick):
    from pysdrlib.base.lib import samples
    block, buf = _block(), samples.Ring()
    buf.reset(4 * N)
    dst = np.empty(N, np.complex64)
    def floor():
        np.copyto(dst, block)
        return dst.copy()
    return Case(lambda: (buf.update(block), buf.read()), floor, items=N)


@bench("buffer.backlog_5M", "buffer", slow=True)
def _(quick):
    """Consumer finds a 0.5 s backlog (5M samples) and drains it"""
    from pysdrlib.base.lib import samples
    big, buf = _block(5_000_000), samples.Ring()
    buf.reset(5_000_000)
    dst = np.empty_like(big)
    def floor():
        np.copyto(dst, big)
        return dst.copy()
    return Case(lambda: (buf.update(big), buf.read()), floor, items=5_000_000)


@bench("buffer.read_chunks", "buffer")
def _(quick):
    """Drain a 16-block backlog in 8192-sample chunks"""
    from pysdrlib.base.lib import samples
    block, buf = _block(16 * N), samples.Ring()
    buf.reset(16 * N)
    def fn():
        buf.update(block)
        while buf.available:
            buf.read(8192)
    return Case(fn, items=16 * N)


# ------------------------------------------------------------------ benchmarks: conversion / drivers
def _raw_int8(n=N):
    return np.random.default_rng(1).integers(-128, 128, 2 * n, dtype=np.int8)


def _make_convert(fmt_name):
    def factory(quick):
        from pysdrlib.base import convert
        fmt = getattr(convert, fmt_name)
        raw = fmt.from_complex64(_block())
        # floor: the cheapest numpy could do for this layout (one scaling pass into a float32 buffer)
        floor = None
        if fmt.dtype is not None and fmt.kind != "float":
            comps = raw.view(fmt.dtype)
            out, scale = np.empty(len(comps), np.float32), np.float32(1 / fmt.full_scale)
            floor = lambda: np.multiply(comps, scale, out=out)
        return Case(lambda: fmt.to_complex64(raw), floor, items=N)
    return factory

for _fmt in ("INT8", "UINT8", "INT16", "INT12", "INT12_PACKED", "FLOAT32"):
    bench(f"convert.{_fmt.lower()}", "convert")(_make_convert(_fmt))


@bench("hackrf.rx_callback", "convert")
def _(quick):
    """The production HackRF receive path, native: convert + queue on the driver's thread (no Python, no
    GIL). Floor = the same conversion alone, so this is the cost of the ring on top of it"""
    try:
        from pysdrlib.hackrf import lib
        from pysdrlib.hackrf.hackrf import HackRF
    except ImportError as exc:
        raise _Skip(f"hackrf unavailable: {exc}")
    raw = _raw_int8()
    dev = lib.hackrf.device()
    dev.set_rx_buffer(4 * N)
    fmt = HackRF.SAMPLE_FORMAT
    return Case(lambda: dev.dispatch_rx(raw), lambda: fmt.to_complex64(raw), items=N)


# ------------------------------------------------------------------ benchmarks: generic device layer
def _sim(rate=20e6, realtime=False, **kw):
    from pysdrlib.sim import Sim
    dev = Sim(realtime=realtime, **kw)
    dev.open()
    dev.initialize(freq=100e6, rate=rate)
    return dev


@bench("sim.pump_16_blocks", "device")
def _(quick):
    """Device -> callback -> convert -> buffer -> get_samples for 16 transfers (2.1M samples)"""
    dev, raw = _sim(), _raw_int8()
    fmt = dev.SAMPLE_FORMAT
    def floor():
        for _ in range(16):
            fmt.to_complex64(raw)
    return Case(lambda: (dev.pump(16), dev.get_samples()), floor, items=16 * N)


@bench("device.set_freq", "device")
def _(quick):
    dev = _sim()
    return Case(lambda: dev.set_rx_freq(100e6))


@bench("device.set_rx_gain", "device")
def _(quick):
    dev = _sim()
    return Case(lambda: dev.set_rx_gain(units.dB(60)))


@bench("device.get_samples_empty", "device")
def _(quick):
    dev = _sim()
    return Case(dev.get_samples)


@bench("sim.stream_20MS", "stream", kind="gauges")
def _(quick):
    """Paced at 20 MS/s with a polling consumer: can pysdrlib keep real time without dropping?"""
    seconds = 0.5 if quick else 1.5
    dev = _sim(rate=MAX_RATE, realtime=True)
    dev.reset_stats()
    got, deadline = 0, time.perf_counter() + seconds
    dev.start_rx()
    t0 = time.perf_counter()
    while time.perf_counter() < deadline:
        got += len(dev.get_samples())
        time.sleep(0.002)
    dev.stop_rx()
    elapsed = time.perf_counter() - t0
    got += len(dev.get_samples())
    expected = dev.blocks * dev.block_samples
    return {
        "dropped": Gauge(dev.dropped, "samples", abs_tol=0),
        "max_lag": Gauge(dev.max_lag * 1e3, "ms", abs_tol=2.0),
        "delivered": Gauge(got / expected if expected else 0, "of produced", lower_is_better=False, abs_tol=1e-6),
        "rate": Gauge(dev.blocks * dev.block_samples / elapsed / 1e6, "MS/s", lower_is_better=False, abs_tol=0.5),
    }


# ------------------------------------------------------------------ benchmarks: file / format IO
_FORMATS_READ = ["i8t", "i16t", "f32", "i4t", "i8o", "i16o", "ci4t", "ci8t", "cf32"]
_FORMATS_WRITE = ["i8t", "ci8t", "cf32", "i4t"]
M = 1 << 20


def _values(fmt):
    rng = np.random.default_rng(2)
    if fmt.is_complex:
        lim = {"ci4t": 7, "ci8t": 127}.get(fmt.name, 1.0)
        return lim * (rng.uniform(-1, 1, M) + 1j * rng.uniform(-1, 1, M))
    if fmt.name.startswith("f"):
        return rng.standard_normal(M)
    lim = {"i4t": 7, "i4o": 7}.get(fmt.name, 100)
    return rng.integers(-lim, lim, M)


for _name in _FORMATS_READ:
    def _make_read(fname):
        def factory(quick):
            from pysdrlib.base import Formats
            fmt = Formats[fname]
            buf = io.BytesIO()
            fmt.write(buf, _values(fmt))
            buf.seek(0)
            def fn():
                buf.seek(0)
                return fmt.read(buf, M)
            return Case(fn, items=M)
        return factory
    bench(f"formats.read.{_name}", "formats")(_make_read(_name))

for _name in _FORMATS_WRITE:
    def _make_write(fname):
        def factory(quick):
            from pysdrlib.base import Formats
            fmt, values, buf = Formats[fname], None, io.BytesIO()
            values = _values(fmt)
            def fn():
                buf.seek(0)
                fmt.write(buf, values)
            return Case(fn, items=M)
        return factory
    bench(f"formats.write.{_name}", "formats")(_make_write(_name))


@bench("file.next_8192", "file")
def _(quick):
    """File.read vs reading the same chunk straight from the format"""
    import tempfile
    from pysdrlib.base import Formats
    from pysdrlib.file import File
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".bin")
    Formats.i16t.write(tmp, np.arange(M) % 30000)
    tmp.close()
    f = File(scale=False)   # (against a floor that reads the stored values)
    f.set_path(tmp.name)
    f.set_fmt("i16t")
    f.open()
    raw = open(tmp.name, "rb")
    def fn():
        if f.cur_samp + 8192 > f.max_samp:
            f.reset()
        return f.read(8192)
    def floor():
        raw.seek(0)
        return Formats.i16t.read(raw, 8192)
    return Case(fn, floor, items=8192)


# ------------------------------------------------------------------ benchmarks: real hardware
@dataclass
class Hardware:
    count: Callable          # the device's native module -> number of attached devices
    cf: float                # a centre frequency the device can tune
    rates: tuple             # sample rates (S/s) to stream at

# Every device with streaming benchmarks, by package name (pysdrlib.<name>)
HARDWARE = {
    "hackrf": Hardware(lambda native: len(native.device_list()), 100e6, (10e6, 20e6)),
    "extio": Hardware(lambda native: native.device_count(), 7.1e6, (8e6, 16e6)),
    "rtl_sdr": Hardware(lambda native: native.device_count(), 100e6, (1.024e6, 2.4e6)),
}


def attached(names=None):
    """Names of the devices (of `names`, default all that have benchmarks) that are plugged in"""
    import importlib
    found = []
    for name in names or HARDWARE:
        try:
            lib = importlib.import_module(f"pysdrlib.{name}.lib")   # loads (or builds) the vendor library
            if HARDWARE[name].count(getattr(lib, name)) > 0:
                found.append(name)
        except Exception:   # not built, library missing, or no permission to enumerate
            pass
    return found


def _stream(name, Fs, cf, seconds):
    """Stream from a real device; measure what the receive path costs and whether it keeps up."""
    import importlib
    device = importlib.import_module(f"pysdrlib.{name}").Device
    with device() as sdr:
        sdr.initialize(freq=cf, rate=Fs)
        got, t0 = 0, time.perf_counter()
        sdr.start_rx()   # resets the driver's counters
        while time.perf_counter() - t0 < seconds:
            got += len(sdr.get_samples())
            time.sleep(0.005)
        sdr.stop_rx()
        elapsed = time.perf_counter() - t0
        got += len(sdr.get_samples())
        native = sdr.device.rx_stats()   # kept on the driver's thread: busy = seconds converting and queueing
        stats = sdr.stats
    return {
        "dropped": Gauge(native["dropped"], "samples", abs_tol=0),
        "missing": Gauge(stats.missing, "samples", abs_tol=0),
        "rate": Gauge(got / elapsed / 1e6, "MS/s", lower_is_better=False, abs_tol=0.5),
        "callback_us": Gauge(native["busy"] / max(native["calls"], 1) * 1e6, "us/transfer", abs_tol=20),
        "callback_load": Gauge(native["busy"] / elapsed * 100, "% of one core", abs_tol=0.5),
    }


def _make_hw(name, hw, rate):
    def factory(quick):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")   # drops are measured, not warned about
                return _stream(name, rate, hw.cf, 1.0 if quick else 3.0)
        except Exception as exc:  # no device / driver missing
            raise _Skip(f"no usable {name}: {exc}")
    return factory

for _name, _hw in HARDWARE.items():
    for _rate in _hw.rates:
        bench(f"{_name}.stream_{_rate / 1e6:g}MS", "hardware", kind="gauges", hardware=True, device=_name)(
            _make_hw(_name, _hw, _rate))


# ------------------------------------------------------------------ results, command line
def record(results):
    """A `_bench.Record` of `run`'s results: each time in µs, each gauge in its unit. (The overheads against numpy are
    ratios of times of a microsecond or less, too noisy to compare runs by: tests/test_benchmarks.py bounds them)"""
    import _bench
    rec = _bench.Record("overhead")
    for name, e in results.items():
        if e["kind"] == "time":
            rec.add(name, e["best"] * 1e6, "us", "lower", tol=None)
        else:
            rec.add(name, e["value"], e["unit"], "lower" if e["lower_is_better"] else "higher",
                    tol=e["abs_tol"] or None)
    return rec


def main(argv=None):
    import _bench
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--quick", action="store_true", help="fewer repeats, skip the slow benchmarks")
    ap.add_argument("--hardware", nargs="*", metavar="DEVICE",
                    help=f"include hardware benchmarks for every supported device that is plugged in; "
                         f"name devices ({', '.join(HARDWARE)}) to run only their hardware benchmarks")
    ap.add_argument("--group", action="append", help="only this group (repeatable)")
    ap.add_argument("--name", action="append", help="only this benchmark (repeatable)")
    ap.add_argument("--list", action="store_true", help="list benchmarks and exit")
    _bench.add_args(ap)
    args = ap.parse_args(argv)
    if args.list:
        for spec in REGISTRY.values():
            print(f"{spec.group:<9}{spec.name}{f'  (needs {spec.device})' if spec.hardware else ''}{'  (slow)' if spec.slow else ''}")
        return 0
    only_hardware = bool(args.hardware)   # devices named: nothing but their hardware benchmarks
    unknown = [d for d in args.hardware or () if d not in HARDWARE]
    if unknown:
        ap.error(f"unknown device {', '.join(unknown)}; choose from {', '.join(HARDWARE)}")
    hardware = args.hardware if only_hardware else args.hardware is not None   # names, True (detect) or False
    if hardware is True and not attached():
        print("no supported SDR is plugged in; running the software benchmarks only")
    print("pysdrlib overhead" + (" (quick)" if args.quick else ""))
    cur = run(names=set(args.name) if args.name else None, groups=set(args.group) if args.group else None,
              quick=args.quick, hardware=hardware, only_hardware=only_hardware, log=print)
    return _bench.finish(args, record(cur["results"]))


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.exit(main())
