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

Losses and misalignments are also *events*: `group.events` (the newest 100), `group.lost` (samples each radio lost since
`start`) to poll, and `@group.on_event` to be called, in the thread that read (the group has no thread of its own). After
one, `resync()` stops every radio and starts them together again. `read(seconds=)` takes each radio's own count for a time
(radios at different rates), `Aligned.stack()` joins blocks of one shape into `(radios, n)`.

A group refuses a radio that is real hardware unless `allow_hardware=True`: a program that tests its alignment on simulated
radios in an air (`open("sim", air=...)`: no hardware) changes nothing in a radio on the bench by mistake. The group never
transmits.
"""
import collections
import time
from dataclasses import dataclass, replace
from typing import Optional

import numpy as np

from . import err, logger, settings
from .base.stream import RxEvent

__all__ = ["RxGroup", "TxGroup", "Aligned"]


log = logger.new("group")


@dataclass
class Aligned:
    """What `RxGroup.read` returns: `samples[i]` and `meta[i]` are radio `i`'s block. `ok`: every block starts at the same
    instant (their `hw_time`s agree to half a sample at the lowest rate) and nothing was lost in any; `offsets`: each
    block's start, seconds after the first radio's"""
    samples: list
    meta: list
    offsets: list
    ok: bool
    skipped: tuple = ()   # `read(latest=True)`: the samples left unread before the block, each radio's

    def __iter__(self):
        return iter(zip(self.samples, self.meta))

    def __len__(self):
        return len(self.samples)

    def stack(self):
        """The blocks as one array, `(radios, n)` (`(radios, channels, n)` for several channels). Raises `err.InvalidValue`
        when their shapes differ (radios at different rates: read `seconds=` and take them one by one)"""
        if len({x.shape for x in self.samples}) != 1:
            raise err.InvalidValue(f"the blocks differ in shape: {[x.shape for x in self.samples]}")
        return np.stack(self.samples)


def _is_hardware(dev) -> bool:
    """Whether `dev` is a radio (else a simulated, replayed or network stream that needs none). A remote device is what its
    server hosts: caps.driver is the hosted class's name, matched against the drivers that open with no radio"""
    from . import _registry
    parts = type(dev).__module__.split(".")
    package = parts[1] if len(parts) > 1 else parts[0]
    if package != "remote":
        return _registry.needs_hardware(package)
    for name in _registry.ls():
        if not _registry.needs_hardware(name):
            try:
                if dev.caps.driver == _registry.get(name).Device.NAME:
                    return False
            except Exception:   # (a driver that can't be loaded isn't this one)
                log.debug("%s can't be loaded", name, exc_info=True)
                continue
    return True


def _sync(devices, clock_source, at, lead, name):
    """Put the radios on one time and pick the start `T` for them all: set the clock source where named, the time at the PPS
    (a clock that is the host's own has none to set), check the clocks agree and `T` is ahead of every one. Returns `T`"""
    for d in devices:
        if clock_source is not None and d.caps.clock_sources:
            d.set_clock_source(clock_source)
    timed = False
    for d in devices:
        try:
            d.set_time(0.0, at_pps=True)
            timed = True
        except err.NotSupported:   # a clock that is the host's own (a simulated radio in an air): nothing to set
            pass
    if timed:
        time.sleep(settings.group.PPS_WAIT)
    began = time.monotonic()
    times = [d.get_time() for d in devices]
    reading = time.monotonic() - began   # the clocks are read one after another: that time passes between them
    if max(times) - min(times) > settings.group.CLOCK_AGREE + reading:
        raise err.InvalidValue(
            f"{name}: the radios' clocks differ by {(max(times) - min(times)) * 1e3:.2f} ms: they share no time "
            f"(a shared reference and a PPS, or an air's wall clock)")
    t = float(at) if at is not None else max(times) + float(settings.group.LEAD if lead is None else lead)
    for d in devices:   # (every check before the first start: one that fails starts none)
        if not t > d.get_time():
            raise err.InvalidValue(f"{name}.start: at={t:.3f} is not after the clock, {d.get_time():.3f}")
    return t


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
        self.events = collections.deque(maxlen=settings.group.EVENTS)   # `RxEvent`s, the newest last (poll it, or `on_event`)
        self.lost = [0] * len(self.devices)   # samples each radio has lost since `start`
        self._listeners = []
        self._forwards = []   # (radio, forwarder) on each radio's `on_event` while started

    # ------------------------------------------------------------------ start and stop
    def start(self, at=None, lead=None, channels=None):
        """Start every radio at `T`: `at` (a time of their shared clock) or `lead` seconds past the latest clock. Returns `T`.
        Raises `err.InvalidValue` when the radios' clocks disagree by more than a millisecond (they don't share a time)"""
        if self._started:
            raise err.Busy("RxGroup: started already (stop() first)")
        for d in self.devices:
            if d.state["rx"]:
                raise err.Busy(f"RxGroup: {type(d).NAME} is receiving already")
        t = _sync(self.devices, self.clock_source, at, lead, "RxGroup")
        started = []
        try:
            for d in self.devices:
                d.start_rx(channels, at=t)
                started.append(d)
        except BaseException:
            for d in started:
                d.stop_rx()
            raise
        for i, d in enumerate(self.devices):
            def forward(e, i=i):   # (loss is the group's own count of each read: the radio's would be a second one)
                if e.kind != "loss":
                    self._publish(replace(e, radio=i))
            self._forwards.append((d, d.on_event(forward)))
        self.start_time, self.channels, self._started = t, channels, True
        self.lost = [0] * len(self.devices)
        return t

    def on_event(self, callback, kinds=None):
        """Call `callback(RxEvent)` for every loss or misalignment `read` finds, and every overload, stall or lock change a radio reports (`Device.on_event`; `RxEvent.radio` says which), in the thread that read (there is none
        of its own: a callback that blocks holds the next read; one that raises is logged and skipped). Returns `callback`,
        so it also decorates"""
        self._listeners.append((callback, None if kinds is None else frozenset(kinds)))
        return callback

    def resync(self, at=None, lead=None):
        """Stop every radio and start them all again together (`start`: the same channels), after a loss or a misalignment.
        Returns the new start time. The counts in `lost` start again; `events` is kept"""
        channels = self.channels
        self.stop()
        return self.start(at=at, lead=lead, channels=channels)

    def tune(self, freq=None, rate=None, *, at=None, lead=None):
        """Change the frequency and/or the sample rate of every radio (every channel the group receives), and start them
        again together: a change to one radio's stream while the others run would leave them off each other's time, so a
        started group is stopped, set, and started again at one time (`start`: the same channels; `at`, `lead`). Not
        started: only set. freq, rate: one number for every radio, or a sequence with one for each (None: left as it is).
        The rate first, then the frequency (a DDC pan where the radio has one: `tune_rx`). If a radio refuses, the others are put back
        as they were and the error is raised (the group started again as it was). Returns the radios' `get_rx_freq`
        and `get_rx_sample_rate`, as `([freq...], [rate...])` of the first channel of each"""
        def each(value, what):
            if value is None:
                return [None] * len(self.devices)
            values = list(value) if isinstance(value, (list, tuple)) else [value] * len(self.devices)
            if len(values) != len(self.devices):
                raise err.InvalidValue(f"RxGroup.tune: {what} for {len(values)} radios, and the group has {len(self.devices)}")
            return values
        freqs, rates = each(freq, "frequencies"), each(rate, "rates")
        was, channels = self._started, self.channels
        if was:
            self.stop()
        before = [[(ch, d.get_rx_freq(ch), d.get_rx_sample_rate(ch)) for ch in (channels if channels is not None else d.rx_channels)]
                  for d in self.devices]
        try:
            for d, f, r in zip(self.devices, freqs, rates):
                for ch in (channels if channels is not None else d.rx_channels):
                    if r is not None:
                        d.set_rx_sample_rate(r, ch)
                    if f is not None:
                        d.tune_rx(f, ch, flush=False)
        except Exception:
            for d, old in zip(self.devices, before):   # (one radio refused: the others are put back, as far as they go)
                for ch, f0, r0 in old:
                    try:
                        d.set_rx_sample_rate(r0, ch)
                        d.tune_rx(f0, ch, flush=False)
                    except Exception:
                        pass
            raise
        finally:
            if was:
                self.start(at=at, lead=lead, channels=channels)
        return ([d.get_rx_freq(self._first(d)) for d in self.devices],
                [d.get_rx_sample_rate(self._first(d)) for d in self.devices])

    def _first(self, d):
        return (self.channels or d.rx_channels)[0]

    def stop(self):
        """Stop every radio's receive stream"""
        for d, forward in self._forwards:
            d.off_event(forward)
        self._forwards = []
        for d in self.devices:
            if d.state["rx"]:
                d.stop_rx()
        self._started = False

    # ------------------------------------------------------------------ read
    def read(self, n=None, timeout=None, *, seconds=None, latest=False, at_gain=None) -> Aligned:
        """`n` samples of every radio (channel 0 of each, or `channels` of `start`: then each block is `(len, n)`), after the
        start. `seconds=` instead of `n`: each radio's samples for that time at its own rate (blocks of different lengths
        for radios at different rates). `timeout` (default: the wait for the start, plus the read's time, plus a second).
        latest: the newest samples, as `Device.read(latest=True)`: what queued up while the program was busy is read and left
        out, the same time of it from every radio, so they stay aligned (`Aligned.skipped` says how much; a loss in it is
        not counted: it is not in the block). Radios that lost their common start show it in the block's `ok`.
        at_gain: the total gain [dB] to put every radio's samples on (`Device.read(at_gain=)`): one number, or a sequence with one
        for each radio. A loss or misalignment is added to `events`, counted in `lost` and given to the `on_event` callbacks"""
        if not self._started:
            raise err.Busy("RxGroup.read: start() first")
        if (n is None) == (seconds is None):
            raise err.InvalidValue("RxGroup.read: give n or seconds=")
        rates = [d.get_rx_sample_rate() for d in self.devices]
        counts = [max(1, round(seconds * r)) if seconds is not None else int(n) for r in rates]
        if timeout is None:
            wait = max(0.0, self.start_time - max(d.get_time() for d in self.devices))
            timeout = wait + max(c / r for c, r in zip(counts, rates)) + 1.0
        skipped = self._skip_queued(counts, rates, timeout) if latest else ()
        if at_gain is None or isinstance(at_gain, (int, float)):
            at_gain = [at_gain] * len(self.devices)
        elif len(at_gain) != len(self.devices):
            raise err.InvalidValue(f"RxGroup.read: at_gain for {len(at_gain)} radios, and the group has {len(self.devices)}")
        samples, metas = [], []
        for d, count, g in zip(self.devices, counts, at_gain):
            x, m = d.read(count, timeout=timeout, meta=True, at_gain=g)
            samples.append(x)
            metas.append(m)
        got = self._aligned(samples, metas)
        got.skipped = skipped
        self._report(got)
        return got

    def _skip_queued(self, counts, rates, timeout):
        """Read and leave out what is queued beyond the block, as much time of it from each radio (the least any has): -> the
        samples each skipped"""
        ahead = min((d.wait_available(0) - c) / r for d, c, r in zip(self.devices, counts, rates))
        skips = [max(0, int(ahead * r)) for r in rates]
        for d, k in zip(self.devices, skips):
            if k:
                d.read(k, timeout=timeout, meta=True)
        return tuple(skips)

    def _report(self, got):
        found = []
        for i, m in enumerate(got.meta):
            first = m[0] if isinstance(m, (list, tuple)) else m
            for offset, missing in first.gaps:
                self.lost[i] += missing
                at = first.index_at(offset) if 0 < offset < first.count else first.index
                found.append(RxEvent("loss", first.channel, at, missing, value=offset, hw_time=first.hw_time,
                                     time=first.time, radio=i))
            offset = got.offsets[i]
            if i and offset is not None and abs(offset) > settings.group.SAMPLE_TOLERANCE / first.rate:
                found.append(RxEvent("misaligned", first.channel, first.index, value=offset, hw_time=first.hw_time, time=first.time, radio=i))
        for e in found:
            self._publish(e)

    def _publish(self, e):
        self.events.append(e)
        for callback, wanted in list(self._listeners):
            if wanted is not None and e.kind not in wanted:
                continue
            try:
                callback(e)
            except Exception:
                log.exception("RxGroup: an on_event callback raised")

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


class TxGroup:
    """Two or more open radios that start transmitting at one time of their shared clock (`start_tx(at=T)` on each: what
    `RxGroup` does for receiving). `devices`: open radios with `caps.timed_tx`; `clock_source`, `allow_hardware`: as `RxGroup`'s.

        with TxGroup([a, b]) as group:
            t = group.start()                  # nothing is sent before T
            group.write([x_a, x_b])            # one block of samples for each radio, written before T or after
            group.stop(drain=True)             # sends what was written, then stops

    **This transmits**, from `start` on, on every radio: only what you `write`, as `Device.write` does. It never calibrates
    or sends anything of its own, and constructing a group makes no transmission."""

    def __init__(self, devices, *, clock_source=None, allow_hardware=False):
        self.devices = list(devices)
        if len(self.devices) < 2:
            raise err.InvalidValue("TxGroup: two or more radios (one starts on its own: start_tx(at=))")
        if len({id(d) for d in self.devices}) != len(self.devices):
            raise err.InvalidValue("TxGroup: the same radio twice")
        for d in self.devices:
            if not allow_hardware and _is_hardware(d):
                raise err.InvalidValue(
                    f"TxGroup: {type(d).NAME} is real hardware: pass allow_hardware=True to start it with the others")
            if not d.caps.timed_tx:
                raise err.NotSupported(f"TxGroup: {type(d).NAME} can't start transmitting at a time (caps.timed_tx)")
        self.clock_source = clock_source
        self.start_time: Optional[float] = None
        self._started = False

    def start(self, at=None, lead=None, channels=None):
        """Start every radio's transmit stream for `T`: `at` or `lead` seconds past the latest clock. Returns `T`. What
        is written is held until `T`"""
        if self._started:
            raise err.Busy("TxGroup: started already (stop() first)")
        for d in self.devices:
            if d.state["tx"]:
                raise err.Busy(f"TxGroup: {type(d).NAME} is transmitting already")
        t = _sync(self.devices, self.clock_source, at, lead, "TxGroup")
        started = []
        try:
            for d in self.devices:
                d.start_tx(channels, at=t)
                started.append(d)
        except BaseException:
            for d in started:
                d.stop_tx()
            raise
        self.start_time, self._started = t, True
        return t

    def write(self, blocks, timeout=None):
        """Queue `blocks[i]` on radio `i` (complex samples, full scale +-1). Returns each radio's count queued"""
        if not self._started:
            raise err.Busy("TxGroup.write: start() first")
        if len(blocks) != len(self.devices):
            raise err.InvalidValue(f"TxGroup.write: a block for each of {len(self.devices)} radios, not {len(blocks)}")
        return [d.write(x, timeout=timeout) for d, x in zip(self.devices, blocks)]

    def stop(self, drain=False):
        """Stop every radio's transmit stream (drain: first send what was written)"""
        for d in self.devices:
            if d.state["tx"]:
                d.stop_tx(drain=drain)
        self._started = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop()
