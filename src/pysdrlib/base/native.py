"""`NativeDevice`: the base of every driver over a compiled extension.

The extension streams on its own thread, converting to complex64 and queueing in C++ without the GIL. This class adds
the Python side: draining the queue, the stall watchdog, drop reporting (`on_drop`, `stats`) and transmit through the
extension's queue. A driver subclasses it and implements only what is particular to its hardware: see
`pysdrlib.contributing`.
"""
import contextlib
import math
import time
import types

import numpy as np

from .. import err, units, warn
from . import caps as _caps
from . import settings
from .device import Device
from .lib import _samples
from .watchdog import StreamStats, Watchdog

# The decimations a DDC gets from the hardware's rate to one it doesn't make, as tried (the hardware at rate * k): whole,
# and without prime factors but 2, 3 and 5, so the DDC's FFTs make the ratio alone (no resampler: pysdrlib.base.lib._samples.Ddc)
DDC_FACTORS = sorted(a * b * c for a in (2 ** i for i in range(13)) for b in (3 ** i for i in range(8))
                     for c in (5 ** i for i in range(6)) if 1 < a * b * c <= 4096)

class NativeDevice(Device):
    """A Device driven by a compiled extension (pybind11, see `csrc/pysdrlib_native/include/hardware_pybind.hpp`).

    The extension's device object, `self.device`, streams on a thread of its own. That thread converts the
    raw samples to complex64 (with the device's sample format) and queues them, all in C++ and without the
    GIL, so a busy Python thread (a GUI redraw, say) cannot hold up the driver and overflow the hardware's
    buffers. `get_samples` drains the queue. A device only implements what is particular to its hardware:
    `_open`, tuning and gain.

        class MyDevice(NativeDevice):
            SAMPLE_FORMAT = convert.INT8
            def _open(self): return lib.mydev.open()
            def _set_rx_freq(self, freq, channel=0): self.device.set_freq(int(freq))

    Receiving is watched (see `Watchdog`), each time `get_samples` or `read` looks at the queue:
    - the device stops delivering for `stall_timeout` seconds: raises `err.StreamStalled`, once any
      samples still buffered have been returned
    - samples were dropped, by the device or because they were not read in time: what `on_drop` says
      ("warn": `warn.Dropped`, "raise": `err.Dropped`, "ignore", or a function called with the count and a message)
    `stats` has the counts; `read(..., meta=True)` says where in the stream they were lost.

    A receive rate the hardware can't make (below its lowest, or between its discrete rates; `caps.rx_rates`) is made by
    pysdrlib's DDC (`pysdrlib.base.lib._samples.Ddc`) in the extension, on the streaming thread: the hardware runs at a whole multiple
    of the rate (x2, 3, 4, 5, 6, 8...: the first it makes), and the DDC filters and decimates, 80% of the rate flat and
    100 dB down beyond it. Everything else (`get_rx_sample_rate`, `read`'s indices, gaps, timestamps) is the stream's at
    the rate set; a transmitter on the same clock runs at the hardware's. `DDC = False` turns it off for a driver, `ddc = False` for one device.
    """
    DDC_IN_DEVICE = False  # the extension has a DDC of its own always (the RX-888's): it counts the input's overload
    DDC = True             # receive rates the hardware doesn't make, through pysdrlib's DDC
    OWN_EXTENSION = True   # streams through an extension of its package's (False: pysdrlib's hardware-less NullDevice)
    BUFFER_SECONDS = 0.5   # how much stream `get_samples` may fall behind by before dropping the oldest
    MAX_BUFFER_SAMPLES = None   # caps that queue, for a device whose declared rate can be anything (None: no cap)
    TRANSFER_SAMPLES = 0   # the most one delivery of the vendor library's holds, where that can be long in time: the
    #                        receive queue holds two at least, whatever BUFFER_SECONDS comes to at a low rate
    STALL_TIMEOUT = 1.0    # seconds without samples before the stream is considered stalled; None: never

    def __init__(self):
        super().__init__()
        self._watchdog = Watchdog(type(self).STALL_TIMEOUT)
        self._dropped_reported = 0
        self.on_drop = "warn"
        self._rx_base = 0          # stream index of the queue's sample 0 (the queue restarts when the rate changes)
        self._read_at = {}         # slot -> (`_rx_position`) as the last read of it left it, for its RxMeta
        self._timed_until = 0.0    # (monotonic) when the stream's timed start is due (`start_rx(at=)`; 0: not timed)
        self._start_lead = {"rx": None, "tx": 0.0}   # seconds a start takes to the first sample (learned: `rx_start_latency`)
        self._rx_host_delay = None  # seconds to the start of a stream started by the computer's clock (`start_rx(at=)`)
        self._tx_hold = None        # ... and to the first sample of a transmit stream (`start_tx(at=)`)
        self._learn_rx = False      # the next samples read say how long the start took
        self._ddc_rate = None      # the receive rate the DDC makes (None: no DDC)...
        self._ddc_source = None    # ... from the hardware's
        self._ddc_logged = None    # (source, rate) of the DDC last logged
        self._ddc_on = bool(type(self).DDC)
        self._ddc_bandwidth = settings.native.DDC_BANDWIDTH   # (`ddc_bandwidth`)
        self._ddc_rejection = settings.native.DDC_REJECTION   # (`ddc_rejection`)
        self._taps = []            # the `RxTap`s open
        self._overload_seen = {}   # (who, slot) -> the input counted at full scale when `take_rx_overload` last looked
        self._ddc_lag = None       # ((rates, filter), the samples the DDC holds): `_in_flight`

    @property
    def stall_timeout(self):
        """Seconds without samples before `get_samples` raises `err.StreamStalled`; None disables"""
        return self._watchdog.stall_timeout
    @stall_timeout.setter
    def stall_timeout(self, seconds):
        self._watchdog.stall_timeout = seconds

    @property
    def stats(self) -> StreamStats:
        """Samples delivered, dropped and missing, and stalls, since `start_rx`"""
        native = self.device.rx_stats()
        self._watchdog.observe(native["samples"], native["age"], native["max_chunk"])
        return self._watchdog.stats(native["dropped"])

    def _rate_changed(self, rate=None):
        """Size the queue, and judge the stream, for a new sample rate; call when it changes. rate: the one the hardware
        chose, where it isn't the one being set (`_rx_rate`)"""
        if self._ddc_rate or type(self).DDC_IN_DEVICE:
            self._apply_ddc_filter()
        if self._ddc_rate:   # the queue holds, and the watchdog counts, what the DDC makes
            self._ddc_source = self._ddc_source if rate is None else rate
            rate = self.device.set_rx_ddc(float(self._ddc_source), float(self._ddc_rate))
            if self._ddc_logged != (self._ddc_source, rate):   # (once for each rate: not for a retune or a restart)
                self._ddc_logged = (self._ddc_source, rate)
                self.log.info("software DDC from %s to %s (the hardware can't make it)",
                              units.format(self._ddc_source, "Hz"), units.format(rate, "Hz"))
        else:
            self._ddc_logged = None
            self.device.set_rx_ddc(0.0, 0.0)
            rate = self._rx_rate if rate is None else rate
        if self._rx_offset:
            self._check_rx_offset()
        if self._notches:
            self._refresh_notches()   # (and again for the new rate)
        if self._digital_db:
            self._set_rx_digital_gain(10 ** (self._digital_db / 20))   # (a radio opened again)
        for tap in self._taps:
            tap.retarget()
        size = self._queue_samples(rate)
        reached = self.device.set_rx_buffer(size, len(self._rx_channels))   # a queue per channel
        if self._state["rx"]:   # resizing the queue discards it and restarts its count: keep the stream's indices going
            self._rx_base += reached
            self._read_at.clear()
            self._rxstate.discard_before(self._rx_base)
            # (the driver's thread stamps the new queue; until then, or if it doesn't, `hw_time` is None)
            self._rxstate.forget_stamps()
        self._dropped_reported = 0
        self._watchdog.set_rate(rate)

    def _queue_samples(self, rate):
        """The samples a receive queue at `rate` holds: BUFFER_SECONDS of them, at least what _queue_floor asks, at most
        MAX_BUFFER_SAMPLES"""
        size = max(int(type(self).BUFFER_SECONDS * rate),
                   self._queue_floor(rate, self._ddc_source if self._ddc_rate else rate))
        limit = type(self).MAX_BUFFER_SAMPLES
        return size if limit is None else min(size, limit)

    def _queue_floor(self, rate, source):
        """The samples a queue at `rate` needs to hold two of the deliveries that arrive at the hardware's rate `source`"""
        return math.ceil(2 * type(self).TRANSFER_SAMPLES * rate / source) if type(self).TRANSFER_SAMPLES else 0

    # --- the DDC (see the class) --- #
    @property
    def ddc(self) -> bool:
        """Whether a receive rate the hardware can't make is made by the software DDC (default: True). False: such a rate
        is clamped to the hardware's, with a warning (`caps.rx_rates` is then empty: the same as `caps.rates`). Set it before the rate is;
        turning it off with a rate in use through the DDC sets the hardware's nearest. A radio with no DDC to turn off
        (its own, as the RX-888's, makes every rate it has) ignores it"""
        return self._ddc_on
    @ddc.setter
    def ddc(self, on):
        on = bool(on) and bool(type(self).DDC)
        if on == self._ddc_on:
            return
        if not on and self._lo_offset:
            if self._state["open"]:
                self.set_rx_lo_offset(0.0)
            self._lo_offset = 0.0
        self._ddc_on = on
        self._caps = None   # (`caps.rx_rates` follows)
        if not on and self._ddc_rate and self._state["open"]:
            self.set_rx_sample_rate(self._ddc_rate)   # clamped now, and the DDC taken off

    def _rx_ddc_rates(self, caps):
        if not self._ddc_on or not caps.rates or not caps.channels.get("rx"):
            return None
        lo, hi = min(r.lo for r in caps.rates), max(r.hi for r in caps.rates)
        return [_caps.Range(max(settings.native.DDC_MIN_RATE, lo / DDC_FACTORS[-1]), hi)]

    def _rx_lo_source(self, rate, offset):
        if not self._ddc_on or type(self).DDC_IN_DEVICE:
            return super()._rx_lo_source(rate, offset)   # (raises: no DDC)
        need = (offset + rate / 2) / settings.native.OFFSET_USABLE
        rates, most = self.caps.rates, self.caps.max_rate(len(self._rx_channels))
        if not rates or need > most:
            return None
        source = self._rx_lo_usual(rate, need, rates, most)
        if source is None:
            return None
        top = min(most, source * settings.native.AT_ONCE_MOST)
        ready = [r for r in self._rx_rates_at_once(need) if need <= r <= top and _caps.contains(rates, r)]
        whole = [r for r in ready if r >= rate and abs(r / rate - round(r / rate)) < 1e-9]   # (cheapest for the DDC)
        return min(whole or ready, default=source)

    def _rx_rates_at_once(self, at_least):
        """The hardware rates from `at_least` up that this radio can change to without stopping its stream, where only
        some are (a B210: those its master clock now running divides to). (): no such difference"""
        return ()

    def _rx_lo_usual(self, rate, need, rates, most):
        for k in DDC_FACTORS:   # (a multiple of the stream's rate is the DDC's cheapest work)
            if need <= rate * k <= most and _caps.contains(rates, rate * k):
                return rate * k
        if _caps.contains(rates, need):
            return need
        return min((r.lo for r in rates if need <= r.lo <= most), default=None)

    def _rx_ddc_for(self, rate):
        rates = self.caps.rates
        if self._ddc_on and self._lo_offset:
            source = self._rx_lo_source(rate, abs(self._lo_offset))
            if source is not None:
                return source
        if not self._ddc_on or _caps.contains(rates, rate):
            return None
        for k in DDC_FACTORS:
            if _caps.contains(rates, rate * k):
                return rate * k
        above = [r.lo for r in rates if r.lo >= rate]   # discrete rates none of which is a multiple: the DDC's ratio
        return min(above) if above else None             # is the nearest it makes (within parts per trillion)

    def _rx_ddc_wanted(self, rate, source):
        before = (self._ddc_rate, self._ddc_source)
        self._ddc_rate, self._ddc_source = rate, source
        return before

    def _rx_ddc_made(self):
        return self.device.set_rx_ddc(float(self._ddc_source), float(self._ddc_rate))

    def _set_ddc_bandwidth(self, share):
        self.ddc_bandwidth = share
    def _get_ddc_bandwidth(self):
        return self._ddc_bandwidth
    def _set_ddc_rejection(self, db):
        self.ddc_rejection = db
    def _get_ddc_rejection(self):
        return self._ddc_rejection
    def _set_ddc(self, on):   # (the `ddc` setting: the same, where `set_setting` reaches it, over a server too)
        self.ddc = on
    def _get_ddc(self):
        return self.ddc

    @property
    def ddc_bandwidth(self) -> float:
        """The share of the DDC's rate out that is passband, flat to a few thousandths of a dB (default 0.8: 80%; 0.5 to
        0.92). The rest, to the edge, is where its filter falls away: a wider passband is a sharper, longer (costlier,
        later) filter, a narrower one more margin at the edges. What lies beyond the rate out's edge never aliases in"""
        return self._ddc_bandwidth
    @ddc_bandwidth.setter
    def ddc_bandwidth(self, share):
        self._set_ddc_filter(self._checked(share, 0.5, 0.92, "ddc_bandwidth"), self._ddc_rejection)

    @property
    def ddc_rejection(self) -> float:
        """How far down the DDC's stopband is [dB] (default 100; 40 to 140): what is beyond its edge, which would alias,
        comes in this much quieter. Less is a shorter filter (cheaper, with less delay), and enough for a front end whose
        converter has no more range than that"""
        return self._ddc_rejection
    @ddc_rejection.setter
    def ddc_rejection(self, db):
        self._set_ddc_filter(self._ddc_bandwidth, self._checked(db, 40.0, 140.0, "ddc_rejection"))

    def _checked(self, value, low, high, name):
        value = float(value)
        if not low <= value <= high:
            raise err.InvalidValue(f"{name} is {low:g} to {high:g}, not {value:g}")
        return value

    def _set_ddc_filter(self, bandwidth, rejection):
        changed = (bandwidth, rejection) != (self._ddc_bandwidth, self._ddc_rejection)
        self._ddc_bandwidth, self._ddc_rejection = bandwidth, rejection
        if changed and self._state["open"]:
            self._apply_ddc_filter()
            if self._ddc_rate:
                self._rate_changed()   # (the DDC made again, with it: the stream goes on, as for a new rate)
            else:
                for tap in self._taps:   # (the taps have the filter too)
                    tap.retarget()

    def _apply_ddc_filter(self):
        self.device.set_rx_filter(self._ddc_bandwidth / 2, self._ddc_rejection)

    def open_rx_tap(self, offset=0.0, rate=None, channel=0, buffer=None):
        """Another receive channel from this radio: a DDC of its own on the stream, `offset` Hz from the frequency the radio
        is tuned to, at `rate` (default: the stream's), read apart from it (`RxTap`, and the module's page). Before or
        while receiving. buffer: seconds queued (default as the stream's). `err.NotSupported` where there is no software
        DDC to make it (`ddc`, the RX-888's own)"""
        from .tap import RxTap
        self._ensure_open("open_rx_tap")
        self._check_channel("rx", channel)
        if not self._ddc_on or type(self).DDC_IN_DEVICE:
            raise err.NotSupported(f"{type(self).NAME} has no software DDC to make a tap with")
        rate = float(self.get_rx_sample_rate(channel) if rate is None else rate)
        if not math.isfinite(float(offset)):
            raise err.InvalidValue(f"a tap's offset is a frequency in Hz, not {float(offset):g}")
        if not rate >= settings.native.DDC_MIN_RATE:   # (and not nan)
            raise err.InvalidValue(f"a tap's rate is at least {settings.native.DDC_MIN_RATE:,.0f} S/s")
        host = types.SimpleNamespace(
            in_rate=lambda: self._rx_rate,   # (the stream as the hardware delivers it, before any DDC of the radio's)
            slot=lambda ch: self._rx_channels.index(ch) if ch in self._rx_channels else 0,
            queue_floor=lambda out_rate: self._queue_floor(out_rate, self._rx_rate),
            forget=lambda tap: self._taps.remove(tap) if tap in self._taps else None)
        tap = RxTap(self, host, channel, offset, rate, type(self).BUFFER_SECONDS if buffer is None else float(buffer))
        self._taps.append(tap)
        return tap

    def _set_rx_digital_gain(self, linear):
        self.device.set_rx_gain_linear(float(linear))

    def _set_rx_notches(self, notches, rate):
        self.device.set_rx_notches([(float(o), float(w)) for o, w in notches], float(rate))

    def _rx_offset_limit(self):
        if not self._ddc_on or type(self).DDC_IN_DEVICE:
            return None
        if not self._ddc_rate:   # the hardware makes the rate: no DDC, and no band beyond it to move in
            return 0.0
        return max(0.0, settings.native.OFFSET_USABLE * self._ddc_source - self._ddc_rate / 2)

    def _set_rx_shift(self, hz):
        self.device.set_rx_shift(float(hz))

    def _check_rx_offset(self):
        """After a rate change: the offset the DDC has now is held to what it allows (or taken off), and given to it again"""
        limit = self._rx_offset_limit() or 0.0
        if self._lo_offset:   # (the radio is moved to suit, after the rate is in: `_place_lo`)
            if abs(self._rx_offset) <= limit + 1e-6:
                self._set_rx_shift(self._rx_shift())
            return
        if abs(self._rx_offset) > limit + 1e-6:
            held = math.copysign(limit, self._rx_offset)
            self._invalid(f"{type(self).NAME}: the offset {self._rx_offset:,.0f} Hz is more than the DDC at this rate "
                          f"allows, ±{limit:,.0f}: using {held:,.0f}, and the radio retuned to keep the frequency")
            centres = self._stream_centres()   # (the frequency received is kept: what the offset can't reach, the radio tunes)
            self._apply_rx_offset(held)
            for ch, freq in centres:
                if freq is not None:
                    self._tune_freq(freq, "rx", ch, False)
        elif self._rx_offset:
            self._set_rx_shift(self._rx_shift())

    def set_rx_overload_level(self, level):
        self.device.set_rx_overload_level(float(level))

    def _rx_overload_counts(self):
        counts = self.device.rx_overload
        if not (self._ddc_rate or type(self).DDC_IN_DEVICE):
            return {}
        found = {ch: counts(slot) for slot, ch in enumerate(self._rx_channels)}
        return {ch: tuple(now) for ch, now in found.items() if now is not None}

    def take_rx_overload(self, channels, who="find_gain"):
        counts = self.device.rx_overload
        if not (self._ddc_rate or type(self).DDC_IN_DEVICE):
            return None
        shares = []
        for ch in channels:
            slot = self._rx_channels.index(ch)
            now = counts(slot)
            if now is None:   # (a fake of the extension)
                return None
            over, total = (a - b for a, b in zip(now, self._overload_seen.get((who, slot), (0, 0))))
            self._overload_seen[(who, slot)] = tuple(now)
            shares.append(over / total if total > 0 else 0.0)
        return shares

    def _in_flight(self):
        if not self._ddc_rate:
            return super()._in_flight()
        # The hardware's samples in transit, and what the DDC holds (a block and its filter's delay), at the stream's rate
        key = (self._rx_rate, self._stream_rate, self._ddc_bandwidth, self._ddc_rejection)
        if self._ddc_lag is None or self._ddc_lag[0] != key:
            ddc = _samples.Ddc(float(key[0]), float(key[1]), False, key[2] / 2, key[3])
            self._ddc_lag = (key, ddc.delay + sum(ddc.fft_sizes[:1]))
        return math.ceil((self.caps.retune_samples + self._ddc_lag[1]) * self._stream_rate / self._rx_rate)

    @property
    def _rx_rate(self):
        """The hardware's receive rate now (in a rate hook, the one being set): with a DDC, what it makes the stream's
        rate (`get_rx_sample_rate`) from"""
        return self._ddc_source if self._ddc_rate else self._now_rate

    @property
    def _stream_rate(self):
        """The receive stream's rate: what its queue holds and its watchdog counts"""
        return self._rx_ddc_made() if self._ddc_rate else self._now_rate

    @contextlib.contextmanager
    def _reconfiguring(self):
        """Around a change that interrupts the receive stream for a while (a restart in the vendor library, a new
        clock): the gap is not a stall or a shortfall, and the stream is judged from what arrives after it"""
        self._watchdog.hold()
        try:
            yield
        finally:
            self._watchdog.release()

    def _close(self):
        for tap in list(self._taps):
            tap.close()
        self.device.close()

    def _rx_failed(self):
        """Why the receive stream ended on an error while the device is still there (the driver's thread gave up), or None.
        A driver that can tell overrides it: once nothing is left to read, `read` raises err.StreamStalled with the reason,
        without waiting for `stall_timeout`"""
        return

    def _start_rx(self):
        self._overload_warned = False
        self._rx_base = 0
        self._read_at.clear()
        self._rate_changed()
        self.device.reset_rx_stats()
        at, now = self._rx_at, time.monotonic()
        host = self._rx_host_delay   # (by the computer's clock: the wait is the extension's, to the microsecond)
        wait = host or 0.0 if at is None else max(0.0, at - self.get_time())
        queued = max(0.0, self._queued_start - now)   # an earlier timed start, which this stream waits behind
        if at is not None and wait < queued:
            raise err.Busy(f"{type(self).NAME}: a start stopped before its time is still queued, {queued:.1f} s from now: "
                           "start after it (or close and open the device)")
        # before the device starts, so its startup counts (a timed start: from the time it is for)
        self._watchdog.start(self._stream_rate, delay=max(wait, queued))
        self._learn_rx = at is None   # (a start the radio times waits for its time: that is not how long it takes to start)
        if host is None:
            self._start_stream(at)
        else:
            self._start_after(host)
        self._timed_until = now + wait if at is not None or host is not None else 0.0
        if at is not None and type(self).START_STAYS_QUEUED:
            self._queued_start = now + wait
    def _start_after(self, delay):
        """Start the extension's receive stream `delay` seconds from now: the extension waits (without the GIL, to the
        microsecond), unless a driver starts its stream itself (`_start_stream`, the simulated radio)"""
        if type(self)._start_stream is NativeDevice._start_stream:
            self.device.start_rx_after(float(delay))
        else:
            self._wait_until(time.time() + delay)
            self._start_stream(None)
    def _start_by_host(self, direction, at):
        """Start `direction` so its first sample is at `at` of the computer's clock: receiving a start early by what the
        radio took to deliver samples last time (`rx_start_latency`), transmitting by holding the queue back until
        `at` less what the vendor library and USB hold (`tx_pipeline`), the stream itself started now"""
        if direction == "rx":
            if self._start_lead["rx"] is None and at - time.time() > settings.native.CALIBRATE_MIN:
                self._calibrate_rx_start()   # (never started: how long it takes is not known, and there is time to find out)
            delay = max(0.0, at - time.time() - (self._start_lead["rx"] or 0.0))
            self._rx_host_delay = delay
            try:
                self._start_rx()
            finally:
                self._rx_host_delay = None
        else:
            lead = self.tx_pipeline(self._tx_channels[0])["in_flight"] + self._start_lead["tx"]
            self._tx_hold = max(0.0, at - time.time() - lead)
            if at - time.time() < lead:   # (the first sample can't be held back less than what the library and USB hold)
                self.log.warning("start_tx(at=): %.0f ms ahead is less than the %.0f ms the pipeline holds: the first sample leaves late by "
                                 "up to %.0f ms", (at - time.time()) * 1e3, lead * 1e3, (lead - (at - time.time())) * 1e3)
            try:
                self._start_tx()
                self._tx_held_until = time.time() + self._tx_hold if self._tx_hold else None   # (the queue takes nothing out until then)
            finally:
                self._tx_hold = None
    def _calibrate_rx_start(self):
        """Start the receive stream, wait for its first samples (`rx_start_latency` learns from them) and stop it again, for
        a timed start that is far enough ahead to take the time. A radio that doesn't deliver is left to the start itself"""
        try:
            self._start_rx()
            try:
                self._rx_wait(1, settings.native.CALIBRATE_TIMEOUT)
                self._learn_start(0)
            finally:
                self._stop_rx()
        except err.Error as exc:
            self.log.debug("start calibration failed: %s", exc)
        self._rxstate.reset()
    @property
    def tx_start_latency(self):
        """Seconds a transmit start by the computer's clock is made early by, over what the vendor library and USB hold
        (`tx_pipeline`): 0 until `measure_tx_start_latency` finds it, or `set_start_latency` (a `frontends.json` entry's
        `tx_start_latency`) says. May be negative: a radio that sends before the queue is released"""
        return self._start_lead["tx"]
    def measure_rx_start_latency(self, repeat=8, timeout=5.0):
        """Start the receive stream `repeat` times and find how long it takes from the call to its first sample, and keep
        the median as `rx_start_latency` (a start by the computer's clock is made that early: `start_rx(at=)` on a radio with no clock).
        It needs no antenna. Returns {"seconds", "spread" (of the runs), "runs", "rate"}"""
        self._ensure_open("measure_rx_start_latency")
        if self._state["rx"]:
            raise err.Busy("stop receiving first: the measurement runs its own streams")
        runs = []
        for _ in range(int(repeat)):
            self.start_rx()
            try:
                self.read(1, timeout=timeout)
                first = self.device.rx_start_latency(0)
                if first is not None and self._stream_rate:
                    runs.append(min(max(first[0] - first[1] / self._stream_rate, 0.0), settings.native.START_LATENCY_MAX))
            finally:
                self.stop_rx()
        if not runs:
            raise err.NotSupported(f"{type(self).NAME} didn't say when its stream began")
        seconds = float(np.median(runs))
        self._start_lead["rx"] = seconds
        return {"seconds": seconds, "spread": float(max(runs) - min(runs)), "runs": [float(r) for r in runs],
                "rate": float(self._stream_rate)}
    def set_start_latency(self, rx=None, tx=None):
        """Tell the radio how long its starts by the computer's clock take, as measured before (`rx_start_latency`,
        `tx_start_latency`), so the first start is as exact as later ones. None leaves one as it is"""
        for direction, value in (("rx", rx), ("tx", tx)):
            if value is not None:
                self._finite(float(value), f"{direction}_start_latency")
                self._start_lead[direction] = float(value)
    @property
    def rx_start_latency(self):
        """Seconds a receive stream takes from `start_rx` to its first sample, as the last start measured it (None before
        one has delivered): what a start by the computer's clock (`start_rx(at=)` on a radio with no clock) is made early by,
        so that the first sample is at the time asked"""
        return self._start_lead["rx"]
    def _learn_start(self, slot):
        """From the first samples after a start: how long it took (the first delivery's samples came before it)"""
        self._learn_rx = False
        first = self.device.rx_start_latency(slot)
        rate = self._stream_rate
        if first is None or not rate:
            return
        seconds, n = first
        latency = min(max(seconds - n / rate, 0.0), settings.native.START_LATENCY_MAX)
        before = self._start_lead["rx"]
        self._start_lead["rx"] = latency if before is None else 0.7 * before + 0.3 * latency
        self.log.trace("a start took %.1f ms to the first sample (now %.1f ms)", latency * 1e3, self._start_lead["rx"] * 1e3)
    def _start_pending(self):
        """Whether the receive stream's timed start is still to come: restarting the stream would lose its time"""
        return self._state["rx"] and time.monotonic() < self._timed_until
    def _start_stream(self, at):
        """Start the extension's receive stream, at device time `at` (None: now; only with `caps.timed_start`)"""
        if at is None:
            self.device.start_rx()
        else:
            self.device.start_rx_at(at)
    def _stop_rx(self):
        self._watchdog.stop()
        self.device.stop_rx()

    def _get_samples(self):
        samples = self.device.read_rx()
        self._check_stream(have_samples=len(samples) > 0)
        return samples

    def _rx_take_all(self):
        # (all that is queued up to a gap, as `_get_samples`, with its place in the stream)
        return self._rx_read(self.device.wait_rx(0, 0.0, 0))

    # --- the generic read path (Device.read) on the native queue --- #
    # slot: the k-th of rx_channels (all queues are fed together, so their indices line up)
    def _rx_wait(self, count, timeout, slot=0):
        ready = self.device.wait_rx(int(count), float(timeout), slot)
        self._check_stream(have_samples=ready > 0)
        return ready
    def _rx_read(self, count, slot=0):
        out = np.empty(int(count), dtype=np.complex64)
        n, first = self._rx_read_into(out, 0.0, slot)
        return out[:n], first
    def _rx_read_into(self, out, timeout, slot=0):
        # one native call: wait, read straight into `out`, and the counters the watchdog needs
        timeout = self._wait_before_read(out, timeout, slot)
        with self._queue_guard():
            n, first, stamps, *counters = self.device.read_rx_into(out, float(timeout), slot)
            self._read_at[slot] = self._position_of(counters)
            if n and stamps:
                self._take_stamp(slot)
            first += self._rx_base
        if slot:   # the stream is judged by its first queue (all are fed together)
            counters = self.device.rx_counters()
        self._check_counters(*counters, have_samples=n > 0)   # outside the guard: `on_drop` may call anything
        if n and self._learn_rx:
            self._learn_start(slot)
        return n, first

    def _wait_before_read(self, out, timeout, slot):
        """Before a read: the time the read itself may wait (a device that waits first, outside `_queue_guard`, returns 0)"""
        return timeout

    def _queue_guard(self):
        """What a read of the queue and the work that resizes it hold (a context manager; nothing by default)"""
        return contextlib.nullcontext()

    def _position_of(self, counters):
        """`_rx_position` from a slot's counters (`rx_counters`, or `read_rx_into`'s)"""
        _, total, _, _, age = counters
        return self._rx_base + total, None if age < 0 else age
    def _read_position(self, slot):
        at = self._read_at.pop(slot, None)   # (where the read just made left the stream: no need to ask again)
        return at if at is not None else self._rx_position(slot)

    def _take_stamp(self, slot):
        """The driver's hardware timestamps (`stamp_rx`) go into the stream's state, so they reach RxMeta.hw_time here,
        and the clients of a server"""
        for index, t in self.device.take_rx_stamps(slot):
            index += self._rx_base
            self._rxstate.stamp(index, t, self._rx_channels[slot])
    def _rx_position(self, slot=0):
        return self._position_of(self.device.rx_counters(slot))
    def _rx_flush(self, slot=0):
        return self.device.flush_rx(slot)   # all of it: a `read_rx` stops at a gap

    # --- transmitting (Device.write) on the native transmit queues, one per channel of the stream --- #
    # The extension's transmit thread (or callback) encodes complex64 to the hardware's format without the GIL
    def _start_tx(self):
        self.device.set_tx_buffer(int(self.TX_BUFFER_SECONDS * (self.get_tx_sample_rate(self.tx_channels[0]) or self._rx_rate)))
        if self._tx_hold is not None:   # (by the computer's clock: sent when the queue is let go)
            self.device.hold_tx(self._tx_hold)
        if self._tx_at is None:
            self.device.start_tx()
        else:
            self.device.start_tx_at(self._tx_at)
    def _stop_tx(self):
        self.device.stop_tx()
    def _tx_write(self, samples, timeout, slot=0):
        return self.device.write_tx(samples, timeout, slot)
    def _tx_check(self):
        tx_error = self.device.tx_error()
        if tx_error:
            raise err.StreamStalled(f"{type(self).NAME} stopped transmitting: {tx_error}")
    def _tx_stats(self, slot=0):
        return self.device.tx_stats(slot)

    @property
    def tx_stats(self):
        """{"written", "sent", "underruns", "pending", "async_errors"} samples counted since start_tx, for the first
        transmit channel (`get_tx_stats(channel)` for others). underruns: samples of silence sent because `write` was
        not keeping up"""
        return self._tx_stats(0)

    def _report_drop(self, count, message):
        policy = self.on_drop
        if callable(policy):
            policy(count, message)
        elif policy == "raise":
            raise err.Dropped(message)
        elif policy == "warn":
            warn.Dropped(message)
        elif policy != "ignore":
            raise ValueError(f"on_drop is 'warn', 'raise', 'ignore' or a function, not {policy!r}")

    def _check_stream(self, have_samples):
        self._check_counters(*self.device.rx_counters(), have_samples=have_samples)

    def _check_counters(self, samples, total, dropped, max_chunk, age, have_samples):
        """Judge the stream by the extension's counters (`rx_counters`): report drops and shortfalls, raise on a stall"""
        report = self._watchdog.check(samples, None if age < 0 else age, max_chunk)
        if dropped > self._dropped_reported:
            count, self._dropped_reported = dropped - self._dropped_reported, dropped
            self._report_drop(count, f"{type(self).NAME}: {count:,} samples dropped because they were not read "
                                     f"within {type(self).BUFFER_SECONDS}s")
        if report.shortfall_start:   # once per episode; stats.missing keeps the total
            self._report_drop(report.missing, f"{type(self).NAME}: delivering fewer samples than {self._stream_rate:,.0f} "
                                              f"samples/s requires (about {report.missing:,} missing in the last window)")
        if not have_samples:
            why = self._rx_lost()
            if why:
                raise err.Lost(f"{type(self).NAME}: {why}")
            failed = self._rx_failed()
            if failed:
                raise err.StreamStalled(f"{type(self).NAME} stopped receiving: {failed}. Call stop_rx() and start_rx() "
                                        "to restart it; if that does not help, close and reopen the device.")
        if report.stalled and not have_samples:
            stats = self.stats
            raise err.StreamStalled(
                f"{type(self).NAME} stopped delivering samples {stats.age:.1f}s ago ({stats.samples:,} received "
                "since start_rx). Call stop_rx() and start_rx() to restart it; if that does not help, close and "
                "reopen the device.")

class MultiChannelNativeDevice(NativeDevice):
    """A `NativeDevice` with several channels each way, over an extension whose device runs the streaming threads
    itself (C++ `ThreadedDevice`): it offers `num_rx_channels`/`num_tx_channels`, `set_rx_channels`/
    `set_tx_channels`, `set_rx_bandwidth`/`set_tx_bandwidth` (which return the bandwidth chosen) and `rx_error`.
    """

    def _channels(self, direction):
        return range(self.device.num_rx_channels() if direction == "rx" else self.device.num_tx_channels())

    def _rx_failed(self):
        """What ended the receive thread, if an error did"""
        if self.device is None or not self._state["rx"]:
            return None
        return self.device.rx_error() or None

    def _set_bandwidth(self, direction, bandwidth, channel=0):
        if direction == "rx":
            return self.device.set_rx_bandwidth(float(bandwidth), channel)
        return self.device.set_tx_bandwidth(float(bandwidth), channel)

    # --- which channels stream --- #
    def _set_rx_channels(self, channels):
        self.device.set_rx_channels(list(channels))
    def _set_tx_channels(self, channels):
        self.device.set_tx_channels(list(channels))
