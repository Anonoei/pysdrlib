"""Radios started together: `RxGroup` starts two or more open radios at one instant of a shared clock and reads them aligned.

    from pysdrlib.group import RxGroup

    with RxGroup([a, b], clock_source="external") as group:
        group.start()                      # clock and time set, every radio started at the same time T
        blocks = group.read(100_000)       # [(samples, RxMeta), ...] one per radio, the first sample of each at T

What it does, in order (`start`): selects the clock source where you name one, sets every radio's time on the
same PPS edge (`set_time(0, at_pps=True)`; a radio whose clock is the host's wall clock, as a simulated radio in an air has,
has no time to set), checks the radios' clocks agree, then `start_rx(at=T)` on each, `T` being `at` or a lead past the
latest clock. Radios started at one time of a shared clock receive the same instants: `RxMeta.hw_time` of each radio's
first block is `T`.

`read` takes `n` samples of every radio and keeps what each radio's stream says: `RxMeta.gaps` stay on the block they
belong to, and `Aligned.ok` says whether the blocks still cover the same instants (a radio that lost samples is behind the
others by what it lost, and each block's `hw_time` and `index` show it). Nothing is dropped or padded to hide a loss.

A group refuses a radio that is real hardware unless `allow_hardware=True`: a program that tests its alignment on simulated
radios in an air (`open("sim", air=...)`: no hardware) changes nothing in a radio on the bench by mistake. The group never
transmits.
"""
import time
from dataclasses import dataclass
from typing import Optional

from . import err, settings

__all__ = ["RxGroup", "Aligned"]



@dataclass
class Aligned:
    """What `RxGroup.read` returns: `samples[i]` and `meta[i]` are radio `i`'s block. `ok`: every block starts at the same
    instant (their `hw_time`s agree to half a sample at the lowest rate) and nothing was lost in any; `offsets`: each
    block's start, seconds after the first radio's"""
    samples: list
    meta: list
    offsets: list
    ok: bool

    def __iter__(self):
        return iter(zip(self.samples, self.meta))

    def __len__(self):
        return len(self.samples)


def _is_hardware(dev) -> bool:
    from . import _registry
    parts = type(dev).__module__.split(".")
    package = parts[1] if len(parts) > 1 else parts[0]
    return _registry.needs_hardware(package)


class RxGroup:
    """Two or more open radios started together and read aligned (see the module's docstring). `devices`: open radios, each
    with `caps.timed_start`; `clock_source`: selected on every radio that has the choice (None: left as
    it is); `allow_hardware`: take radios that are real hardware"""

    def __init__(self, devices, *, clock_source=None, allow_hardware=False):
        self.devices = list(devices)
        if len(self.devices) < 2:
            raise err.InvalidValue("RxGroup: two or more radios (one starts on its own: start_rx(at=))")
        if len({id(d) for d in self.devices}) != len(self.devices):
            raise err.InvalidValue("RxGroup: the same radio twice")
        for d in self.devices:
            if not allow_hardware and _is_hardware(d):
                raise err.InvalidValue(
                    f"RxGroup: {type(d).NAME} is real hardware: pass allow_hardware=True to start it with the others")
            if not d.caps.timed_start:
                raise err.NotSupported(f"RxGroup: {type(d).NAME} can't start receiving at a time (caps.timed_start)")
        self.clock_source = clock_source
        self.start_time: Optional[float] = None
        self.channels = None
        self._started = False

    # ------------------------------------------------------------------ start and stop
    def start(self, at=None, lead=None, channels=None):
        """Start every radio at `T`: `at` (a time of their shared clock) or `lead` seconds past the latest clock. Returns `T`.
        Raises `err.InvalidValue` when the radios' clocks disagree by more than a millisecond (they don't share a time)"""
        if self._started:
            raise err.Busy("RxGroup: started already (stop() first)")
        for d in self.devices:
            if d.state["rx"]:
                raise err.Busy(f"RxGroup: {type(d).NAME} is receiving already")
        for d in self.devices:
            if self.clock_source is not None and d.caps.clock_sources:
                d.set_clock_source(self.clock_source)
        timed = False
        for d in self.devices:
            try:
                d.set_time(0.0, at_pps=True)
                timed = True
            except err.NotSupported:   # a clock that is the host's own (a simulated radio in an air): nothing to set
                pass
        if timed:
            time.sleep(settings.group.PPS_WAIT)
        times = [d.get_time() for d in self.devices]
        if max(times) - min(times) > settings.group.CLOCK_AGREE:
            raise err.InvalidValue(
                f"RxGroup: the radios' clocks differ by {(max(times) - min(times)) * 1e3:.2f} ms: they share no time "
                f"(a shared reference and a PPS, or an air's wall clock)")
        t = float(at) if at is not None else max(times) + float(settings.group.LEAD if lead is None else lead)
        for d in self.devices:   # (every check before the first start: one that fails starts none)
            if not t > d.get_time():
                raise err.InvalidValue(f"RxGroup.start: at={t:.3f} is not after the clock, {d.get_time():.3f}")
        started = []
        try:
            for d in self.devices:
                d.start_rx(channels, at=t)
                started.append(d)
        except BaseException:
            for d in started:
                d.stop_rx()
            raise
        self.start_time, self.channels, self._started = t, channels, True
        return t

    def stop(self):
        """Stop every radio's receive stream"""
        for d in self.devices:
            if d.state["rx"]:
                d.stop_rx()
        self._started = False

    # ------------------------------------------------------------------ read
    def read(self, n, timeout=None) -> Aligned:
        """`n` samples of every radio (channel 0 of each, or `channels` of `start`: then each block is `(len, n)`), after the
        start. `timeout` (default: the wait for the start, plus `n` at the lowest rate, plus a second)"""
        if not self._started:
            raise err.Busy("RxGroup.read: start() first")
        if timeout is None:
            rate = min(d.get_rx_sample_rate() for d in self.devices)
            wait = max(0.0, self.start_time - max(d.get_time() for d in self.devices))
            timeout = wait + n / rate + 1.0
        samples, metas = [], []
        for d in self.devices:
            x, m = d.read(n, timeout=timeout, meta=True)
            samples.append(x)
            metas.append(m)
        return self._aligned(samples, metas)

    def _aligned(self, samples, metas) -> Aligned:
        firsts = [m[0] if isinstance(m, (list, tuple)) else m for m in metas]
        times = [m.hw_time for m in firsts]
        lossless = all(not m.gaps and not m.discarded for m in firsts)
        if any(t is None for t in times):
            offsets, same = [None] * len(firsts), False
        else:
            offsets = [t - times[0] for t in times]
            tolerance = settings.group.SAMPLE_TOLERANCE / min(m.rate for m in firsts)
            same = max(times) - min(times) <= tolerance
        return Aligned(samples, metas, offsets, bool(same and lossless))

    # ------------------------------------------------------------------ with
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop()
