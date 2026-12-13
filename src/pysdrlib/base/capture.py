"""The algorithms over a device's public calls: `Device.sweep` and `Device.find_gain` (documented there)"""
import dataclasses
import math
import time

import numpy as np

from .. import err
from .. import units
from . import gain as gains
from .bandsnr import band_snr_gains
from . import settings
from . import track

def _sweep_freqs(dev, start, stop, step, channel):
    """The centre frequencies of `Device.sweep`"""
    if stop is None:
        freqs = np.asarray(list(np.atleast_1d(start)), dtype=float)
    else:
        if step is None:
            step = 0.8 * (dev.get_rx_sample_rate(channel) or dev.caps.default_rate)
        if step == 0 or (stop - start) * step < 0:
            raise ValueError(f"step {step} doesn't go from {start} to {stop}")
        freqs = start + step * np.arange(int(np.floor((stop - start) / step + 1e-9)) + 1)
    if not len(freqs):
        raise ValueError("no frequencies to sweep")
    return freqs

def _tune_off_centre(dev, f, offset, channel):
    """Tune to `f` + the offset: (what was tuned, the offset used). At the end of the radio's range the offset goes the
    other way, or not at all: `f` itself is what's asked"""
    for off in dict.fromkeys((offset, -offset, 0.0)):
        try:
            return dev.set_rx_freq(float(f) + off, channel=channel, flush=True) - off, off
        except err.InvalidValue:
            if not off:
                raise

def _read_step(dev, count, timeout, channel, on_drop, retries, tuned):
    """One step's samples, and again where `on_drop="retry"` and some were lost"""
    for attempt in range(int(retries) + 1 if on_drop == "retry" else 1):
        try:
            return dev.read(count, timeout=timeout, meta=True, channel=channel, on_drop="raise" if on_drop else None)
        except err.Dropped as e:
            if on_drop != "retry" or attempt == int(retries):
                raise
            dev.log.debug("sweep at %g Hz lost %d samples: capturing it again", tuned, e.lost)

def sweep(dev, start, stop, step, count, timeout, meta, channel, repeat, offset, skip, on_drop, retries, gain, like=None, find=None, keep=None):
    """`Device.sweep`"""
    if on_drop not in (None, "raise", "retry"):
        raise ValueError(f"on_drop is None, 'raise' or 'retry', not {on_drop!r}")
    freqs = _sweep_freqs(dev, start, stop, step, channel)
    if like is not None:
        gain = _like(dev, like, channel, gain)
    started = not dev.state["rx"]
    if started:
        dev.start_rx(channels=None if channel in dev.rx_channels else (channel,))
    shift, shift_of = None, None
    find = dict(find or {})
    if set(find) - FIND_OPTIONS:
        raise err.InvalidValue(f"sweep: find takes {', '.join(sorted(FIND_OPTIONS))}, not {', '.join(sorted(set(find) - FIND_OPTIONS))}")
    auto = isinstance(gain, str) and gain in AUTO
    keeping = _keep_options(keep, find)
    tiles = 0
    near = None   # (auto: the last step's gain, where the next step's search starts)
    to_set = None if auto else gain   # (set once tuned: a range may follow the frequency)
    try:
        while True:
            for f in freqs:
                tuned, off = _tune_off_centre(dev, f, offset, channel)
                if to_set is not None:
                    dev.set_rx_gain(to_set, channel=channel, flush=True)
                    to_set = None
                if auto and not (keeping and tiles):   # (kept: searched for at the first tile, then held)
                    dev.find_gain(channel=channel, timeout=timeout, skip=skip, goal=AUTO[gain], near=near, **find)
                    near = dev.get_rx_gain_db(channel=channel)
                if skip:
                    dev.read(int(skip), timeout=timeout, channel=channel)
                x, m = _read_step(dev, count, timeout, channel, on_drop, retries, tuned)
                if auto or keeping:   # (what is returned is checked, not only what the search read)
                    x, m = _unclipped(dev, x, m, keeping, tiles, find, (count, timeout, channel, on_drop, retries, tuned, skip))
                tiles += 1
                clip = gains.clip_fraction(x) if meta else None   # (before the shift: it moves no sample past full scale, but the count is the radio's)
                if off:
                    # the signal at `tuned` sat at -off (+off where the chain mirrors the spectrum)
                    up = -off if dev.get_rx_inverted(channel) else off
                    if shift is None or len(shift) != count or shift_of != (up, m.rate):
                        shift_of = (up, m.rate)
                        shift = np.exp(2j * np.pi * up / m.rate * np.arange(count)).astype(np.complex64)
                    x *= shift   # bring it to the middle
                    m = dataclasses.replace(m, freq=m.freq - off)
                if meta:
                    m = dataclasses.replace(m, gain_db=dev.get_rx_gain_db(channel=channel))
                    m = dataclasses.replace(m, clip=clip)
                yield (tuned, x, m) if meta else (tuned, x)
            if not repeat:
                break
    finally:
        if started and dev.state["rx"]:
            dev.stop_rx()

def _keep_options(keep, find):
    """`sweep(keep=)`: None (off), True, or {"step_db", "up_every"}: the step and how often a step up is tried"""
    if keep is None or keep is False:
        return None
    options = {"step_db": settings.sweep.STEP_DB, "up_every": settings.sweep.UP_EVERY}
    if keep is not True:
        if not isinstance(keep, dict) or set(keep) - set(options):
            raise err.InvalidValue(f"sweep: keep is True or a dict of {', '.join(options)}, not {keep!r}")
        options.update(keep)
    if not float(options["step_db"]) > 0 or int(options["up_every"]) < 1:
        raise err.InvalidValue(f"sweep: keep's step_db is above 0 and up_every at least 1, not {options!r}")
    return options

def _unclipped(dev, x, m, keeping, tiles, find, read_args):
    """A tile with its gain stepped down (`settings.sweep.STEP_DB`, or the kept step) and read again while it clips; with `keeping`, every
    `up_every` tiles a step up is tried and kept where that tile doesn't clip. Returns (samples, meta)"""
    count, timeout, channel, on_drop, retries, tuned, skip = read_args
    max_clip = find.get("max_clip", gains.MAX_CLIP)
    level = find.get("clip_level", gains.CLIP_LEVEL)
    step = float(keeping["step_db"]) if keeping else settings.sweep.STEP_DB

    def clips(y):
        return gains.clip_fraction(y, level) > max_clip

    def again(db):
        dev.set_rx_gain(units.dB(db), channel=channel, flush=True)
        if skip:
            dev.read(int(skip), timeout=timeout, channel=channel)
        return _read_step(dev, count, timeout, channel, on_drop, retries, tuned)

    here = dev.get_rx_gain_db(channel=channel)
    if clips(x):
        for _ in range(settings.sweep.MAX_STEPS):
            here -= step
            x, m = again(here)
            if not clips(x):
                break
    elif keeping and tiles and tiles % int(keeping["up_every"]) == 0:   # (the signal may have gone: more gain is more SNR)
        top = dev.caps.gain_range("rx").hi if hasattr(dev, "caps") else here + step
        if here + step > top + 1e-9:
            return x, m   # (already at the most the radio has)
        up_x, up_m = again(here + step)
        if clips(up_x):
            x, m = again(here)
        else:
            x, m = up_x, up_m
    return x, m

def _like(dev, like, channel, gain):
    """`sweep(like=)`: `channel` takes `like`'s antenna choice (auto stays auto) and, unless `gain` says one, its gain"""
    if like == channel:
        return gain
    port = None if dev.is_rx_antenna_auto(like) else dev.get_rx_antenna(like)
    if dev.is_rx_antenna_auto(like):
        dev.set_rx_antenna("auto", channel)
    elif port is not None and port in dev.rx_antennas(channel):   # (a channel without that port keeps its own)
        dev.set_rx_antenna(port, channel)
    if gain is not None:
        return gain
    mode = dev.get_rx_gain_mode(like)
    return units.GainSearch.AUTO if mode == units.GainMode.TRACK else \
        units.GainSearch.AUTO_CLIP if mode == units.GainMode.TRACK_CLIP else units.dB(dev.get_rx_gain_db(channel=like))

FIND_OPTIONS = {"max_clip", "clip_level", "headroom_db", "count", "confirm", "knee_margin_db", "seconds"}   # `sweep(find=)`: what `find_gain` takes for a step
# What `set_rx_gain` (and `sweep(gain=)`, `initialize(rx_gain=)`, `record --gain`) take for `find_gain`: its goal
AUTO = {units.GainSearch.AUTO: "snr", units.GainSearch.AUTO_CLIP: "clip"}   # gain search -> find_gain's goal
GOALS = ("clip", "snr")

class _Loopback:
    """A known burst, and finding it in what the receiver read: `measure_tx_rx_latency`'s and `measure_tx_start_latency`'s"""
    def __init__(self, dev, burst_seconds):
        self.dev = dev
        self.rx, self.tx = dev.rx_channels[0], dev.tx_channels[0]
        self.rate = rate = dev.get_rx_sample_rate(self.rx)
        if abs(dev.get_tx_sample_rate(self.tx) - rate) > 1e-6 * rate:
            dev.set_tx_sample_rate(rate, self.tx)
        n = max(256, int(round(float(burst_seconds) * rate)))
        rng = np.random.default_rng(1)
        amplitude = settings.latency.BURST_AMPLITUDE
        self.burst = (amplitude * (rng.choice([-1.0, 1.0], n) + 1j * rng.choice([-1.0, 1.0], n))).astype(np.complex64)
        self.count = int(round((settings.latency.TX_AFTER + settings.latency.TRAIL) * rate)) + n
        self.size = 1 << int(self.count + n - 1).bit_length()
        self.reference = np.conj(np.fft.fft(self.burst, self.size))
        self.ratios = []

    def run(self, timeout, tx_at, host=False):
        """Receive from a second ahead, transmit the burst (`tx_at` is what `start_tx(at=)` takes: the radio's clock, or the
        computer's with `host`), and the radio's time of the burst's first sample as received"""
        dev, rate, count = self.dev, self.rate, self.count
        dev.start_rx(at=dev.get_time() + settings.latency.RX_AHEAD)
        try:
            at = tx_at()
            dev.start_tx(at=at)
            x = meta = None
            try:
                dev.write(self.burst, timeout=timeout)
                if host:   # (the queue is held until `at`: read meanwhile, and a drain after it isn't a stall)
                    x, meta = dev.read(count, timeout=timeout, meta=True)
                dev.stop_tx(drain=True)
            except BaseException:
                if dev.state["tx"]:
                    dev.stop_tx()
                raise
            if meta is None:
                x, meta = dev.read(count, timeout=timeout, meta=True)
        finally:
            dev.stop_rx()
        if meta.hw_time is None:
            raise err.NotSupported(f"{type(dev).NAME} gives no time of its clock with its samples (RxMeta.hw_time)")
        if meta.gaps:
            raise err.Dropped(f"{sum(g[1] for g in meta.gaps):,} samples were lost during the measurement: run it again")
        magnitude = np.abs(np.fft.ifft(np.fft.fft(x, self.size) * self.reference))[:count]
        k = int(np.argmax(magnitude))
        floor = float(np.median(magnitude))
        ratio = float(magnitude[k]) / floor if floor > 0 else float("inf")
        if not ratio >= settings.latency.PEAK_RATIO:
            raise err.NotSupported(f"the burst wasn't found in what was received (its correlation stands {ratio:.1f} times above the "
                                   f"median, {settings.latency.PEAK_RATIO:g} needed): connect the transmitter to the receiver, "
                                   f"or raise the transmit gain or the receive gain")
        shift = 0.0
        if 0 < k < count - 1:   # (the peak's place between two samples)
            a, b, c = float(magnitude[k - 1]), float(magnitude[k]), float(magnitude[k + 1])
            if a - 2 * b + c:
                shift = 0.5 * (a - c) / (a - 2 * b + c)
        self.ratios.append(ratio)
        return meta.hw_time + (k + shift) / rate

    @property
    def peak_db(self):
        return 20 * math.log10(min(self.ratios))


def _need_loopback(dev):
    caps = dev.caps
    if not (caps.timed_tx and caps.timed_start and caps.full_duplex):
        raise err.NotSupported(f"{type(dev).NAME} can't transmit and receive at once on one clock (caps.timed_tx, timed_start, full_duplex)")
    if dev.state["rx"] or dev.state["tx"]:
        raise err.Busy("stop receiving and transmitting first: the measurement runs its own streams")


def measure_tx_rx_latency(dev, burst_seconds, repeat, timeout):
    """`Device.measure_tx_rx_latency`: a known burst transmitted at a time of the radio's clock and found in what it receives, `repeat`
    times; the time from one to the other, with how far the runs differ"""
    _need_loopback(dev)
    loop = _Loopback(dev, burst_seconds)
    found = []
    for _ in range(int(repeat)):
        start_tx = None

        def at():
            nonlocal start_tx
            start_tx = dev.get_time() + settings.latency.RX_AHEAD + settings.latency.TX_AFTER
            return start_tx
        found.append(loop.run(timeout, at) - (start_tx or 0.0))
    seconds = float(np.median(found))
    dev.caps.tx_rx_latency, dev.caps.tx_rx_latency_measured = seconds, True
    rate = loop.rate
    return {"seconds": seconds, "samples": seconds * rate, "rate": float(rate), "spread": float(max(found) - min(found)),
            "runs": [float(f) for f in found], "peak_db": loop.peak_db, "freq": dev.get_rx_freq(loop.rx)}


def _clock_offset(dev, rounds=15):
    """(the radio's clock less the computer's, how far that may be out): the radio read between two readings of the
    computer's, the quickest of `rounds`"""
    best = None
    for _ in range(rounds):
        before = time.time()
        device = dev.get_time()
        after = time.time()
        if best is None or after - before < best[1]:
            best = (device - (before + after) / 2, after - before)
    return best[0], best[1] / 2


def measure_tx_start_latency(dev, burst_seconds, repeat, timeout):
    """`Device.measure_tx_start_latency`: starts by the computer's clock, as a radio with none starts them, on a radio that has
    a clock to see where the burst went out; the lead the transmit start needs to be at the time asked"""
    _need_loopback(dev)
    if dev.tx_start_latency is None:
        raise err.NotSupported(f"{type(dev).NAME} starts by the computer's clock in the radio itself: nothing to measure")
    caps = dev.caps
    if not caps.tx_rx_latency_measured:
        measure_tx_rx_latency(dev, burst_seconds, 1, timeout)   # (the radio's own transmit-to-receive time comes out of it)
    loop = _Loopback(dev, burst_seconds)
    offset, clock_error = _clock_offset(dev)
    lead = dev.tx_start_latency
    errors = []
    with dev.host_clock_starts():
        for _ in range(int(repeat)):
            asked = None

            def at():
                nonlocal asked
                asked = time.time() + settings.latency.RX_AHEAD + settings.latency.TX_AFTER
                return asked
            onset = loop.run(timeout, at, host=True)
            errors.append((onset - offset) - caps.tx_rx_latency - asked)   # (late: positive)
    error = float(np.median(errors))
    dev.set_start_latency(tx=lead + error)
    return {"seconds": lead + error, "error": error, "spread": float(max(errors) - min(errors)),
            "runs": [float(e) for e in errors], "clock_error": clock_error, "peak_db": loop.peak_db,
            "rate": float(loop.rate), "freq": dev.get_rx_freq(loop.rx)}


def _count_input_from_here(dev, channels, target, timeout):
    """Start counting a DDC's input at full scale (`take_rx_overload`) past what the last change's flush skips: what
    arrives until then is still at the setting before. (Nothing to do without a DDC)"""
    if dev.take_rx_overload(channels) is None:
        return
    # (past the first the flush lets through. A block, not one sample: a read skips its own size at a time)
    dev.read(4096, timeout=timeout, channel=target)
    dev.take_rx_overload(channels)


class _ClipSearch:
    """`find_gain`'s search for the most gain that doesn't clip: the reads (`look`), the gains tried and what they gave
    (`measured`), and each channel's bracket of settings"""

    def __init__(self, dev, channels, multi, count, max_clip, clip_level, headroom_db, confirm, timeout, skip, goal, near):
        self.dev, self.channels, self.count, self.max_clip = dev, channels, count, max_clip
        self.clip_level, self.headroom_db, self.timeout, self.skip = clip_level, headroom_db, timeout, skip
        self.goal, self.near = goal, near
        self.target = channels if multi else channels[0]
        self.joint = multi and dev.caps.shared.get("gain", "channel") != "channel"
        self.confirm = 4 * int(count) if confirm is None else int(confirm)
        self.steps = {ch: gains.settings_of(dev.rx_gain_stages(ch)) for ch in channels}
        self.measured = {ch: {} for ch in channels}   # gain in effect [dB] -> share of samples clipping
        # goal="snr": each read's quiet spectrum and floor, for its ladder ({channel: {gain in effect [dB]: ...}})
        self.spectra, self.floors = {ch: {} for ch in channels}, {ch: {} for ch in channels}
        self.seen = None   # the input's share at full scale, for the last look (what a DDC hides: see Device.take_rx_overload)
        self.bursts = dict.fromkeys(channels, 0.0)   # how far each channel's loudest stood over its quiet, in any look
        self.lo, self.hi = {}, {}   # each channel's bracket: see `bracket`
        self.at = {}                # the setting each ends at (an index)
        self.clip_db, self.chosen = {}, {}

    def set_gains(self, want):
        """Set each channel's gain (dB): {channel: the gain in effect}"""
        got = {}
        for ch, g in want.items():
            self.dev.set_rx_gain(units.dB(g), channel=ch, flush=True)
            got[ch] = self.dev.get_rx_gain_db(channel=ch)
        return got

    def look(self, n):
        """`n` samples of every channel, (channels, n), after `skip`"""
        dev, timeout = self.dev, self.timeout
        if self.skip:
            dev.read(int(self.skip), timeout=timeout, channel=self.target)
        _count_input_from_here(dev, self.channels, self.target, timeout)
        x = np.atleast_2d(dev.read(int(n), timeout=timeout, channel=self.target))
        self.seen = dev.take_rx_overload(self.channels)
        if self.headroom_db is None:
            for ch, row in zip(self.channels, x):
                self.bursts[ch] = max(self.bursts[ch], gains.burst_db(row))
        return x

    def over_of(self, x):
        """Each channel's share of `x` clipping: or its input's, where a DDC hid it"""
        over = gains.clip_share(x, self.clip_level)
        return over if self.seen is None else np.maximum(over, self.seen)

    def clipping(self, want, n, cache=True):
        """Set each channel's gain (dB), and the share of `n` samples clipping, by channel. With cache, a gain a
        channel already got is not read again (several settings asked for can come out the same)"""
        channels, measured = self.channels, self.measured
        got = self.set_gains(want)
        if cache and all(got[ch] in measured[ch] for ch in channels):
            return {ch: measured[ch][got[ch]] for ch in channels}
        x = self.look(n)
        over = self.over_of(x).tolist()
        share = dict(zip(channels, [max(over)] * len(over) if self.joint else over))
        if cache:
            for ch in channels:
                measured[ch][got[ch]] = share[ch]
            if self.goal == "snr":   # (a step of the ladder, if it falls near one)
                p, floor = np.atleast_2d(gains.quiet_psd(x)), np.atleast_1d(gains.quiet_floor(x))
                for i, ch in enumerate(channels):
                    self.spectra[ch][got[ch]], self.floors[ch][got[ch]] = p[i], float(floor[i])
        return share

    def start_at(self, ch):
        """The index of the setting the search starts at: the highest not over `near`, or the most gain"""
        near, steps = self.near, self.steps[ch]
        want = near.get(ch, near.get(str(ch))) if isinstance(near, dict) else near   # (over JSON: "0")
        if want is None:
            return len(steps) - 1
        return max(0, int(np.searchsorted(steps, float(want) + 1e-9)) - 1)

    def bracket(self):
        """Each channel's bracket: lo, the index of the highest setting known not to clip (-1: none), and hi, of the
        lowest known to clip (len: none); None while not known. From `near`, it gallops out (1, 2, 4... settings)
        until it is known, then halves"""
        channels, steps, lo, hi = self.channels, self.steps, self.lo, self.hi
        top = {ch: len(steps[ch]) - 1 for ch in channels}
        first = {ch: self.start_at(ch) for ch in channels}
        share = self.clipping({ch: steps[ch][first[ch]] for ch in channels}, self.count)
        stride = dict.fromkeys(channels, 1)
        for ch in channels:
            if share[ch] <= self.max_clip:
                lo[ch], hi[ch] = first[ch], len(steps[ch]) if first[ch] == top[ch] else None
            else:
                hi[ch], lo[ch] = first[ch], -1 if first[ch] == 0 or self.near is None else None
        while True:
            probe = {}
            for ch in channels:
                if hi[ch] is None:
                    probe[ch] = min(lo[ch] + stride[ch], top[ch])
                elif lo[ch] is None:
                    probe[ch] = max(hi[ch] - stride[ch], 0)
                elif hi[ch] - lo[ch] > 1:
                    probe[ch] = (lo[ch] + hi[ch]) // 2
            if not probe:
                break
            share = self.clipping({ch: steps[ch][probe[ch] if ch in probe else max(lo[ch], 0)] for ch in channels},
                                  self.count)
            for ch, i in probe.items():
                galloping = hi[ch] is None or lo[ch] is None
                if share[ch] <= self.max_clip:
                    lo[ch] = i
                    if hi[ch] is None and i == top[ch]:
                        hi[ch] = len(steps[ch])
                else:
                    hi[ch] = i
                    if lo[ch] is None and i == 0:
                        lo[ch] = -1
                if galloping:
                    stride[ch] *= 2

    def confirm_down(self):
        """A longer look at the setting found (a window can miss a burst), a setting down where one still clips"""
        channels = self.channels
        self.at = {ch: max(self.lo[ch], 0) for ch in channels}
        while self.confirm:
            share = self.clipping({ch: self.steps[ch][self.at[ch]] for ch in channels}, self.confirm, cache=False)
            down = [ch for ch in channels if share[ch] > self.max_clip and self.at[ch] > 0]
            if not down:
                break
            for ch in down:
                self.at[ch] -= 1

    def choose(self):
        """Each channel's gain: the highest that doesn't clip, less the headroom"""
        for ch in self.channels:
            steps = self.steps[ch]
            if self.lo[ch] < 0:
                self.dev.log.warning("find_gain: channel %s clips even at the lowest gain", ch)
            gain = self.clip_db[ch] = steps[self.at[ch]]
            back = self.headroom_db
            if back is None:   # (room over a signal that comes and goes: a later burst may be stronger than any seen)
                back = settings.gain.BURST_HEADROOM_DB if self.bursts[ch] > settings.gain.BURST_DB else 0.0
            if back:
                gain = max([g for g in steps if g <= gain - back] or [steps[0]])
            self.chosen[ch] = gain

def find_gain(dev, channel, count, max_clip, clip_level, headroom_db, confirm, timeout, skip, capture, goal="clip",
              report=False, knee_margin_db=6.0, near=None, signal=None, empty=None):
    """`Device.find_gain`"""
    if (signal is None) != (empty is None):
        raise err.InvalidValue("find_gain: signal and empty come together (the band to raise and the band that has none)")
    if signal is not None:
        goal = "snr"
    if goal not in GOALS:
        raise err.InvalidValue(f"find_gain: goal is one of {', '.join(GOALS)}, not {goal!r}")
    multi = not np.isscalar(channel)
    channels = tuple(channel) if multi else (channel,)
    if dev.state["rx"] and not set(channels) <= set(dev.rx_channels):
        raise err.InvalidValue(f"find_gain: channels {list(channels)} aren't all receiving (rx_channels "
                               f"{list(dev.rx_channels)}): stop_rx() first, or start_rx(channels=...) with them")
    for ch in channels:
        if dev.get_rx_gain_mode(ch) not in ("manual", *track.MODES):   # (tracking: its own search)
            dev.set_rx_gain_mode("manual", ch)
    search = _ClipSearch(dev, channels, multi, count, max_clip, clip_level, headroom_db, confirm, timeout, skip, goal, near)
    dev.set_rx_overload_level(clip_level)
    started = not dev.state["rx"]
    if started:
        dev.start_rx(channels=None if channels == (0,) and 0 in dev.rx_channels else channels)
    try:
        with gains.quiet_rounding():
            search.bracket()
            search.confirm_down()
            search.choose()
            reports = {ch: gains.GainReport(0.0, 0.0, search.clip_db[ch]) for ch in channels}
            chosen, splits = search.chosen, {}
            if signal is not None:
                chosen = band_snr_gains(dev, channels, search.steps, chosen, search.set_gains, search.look, count, signal, empty,
                                        reports)
                splits = {}
            elif goal == "snr":
                chosen, splits = snr_gains(dev, channels, search.steps, chosen, reports, search.set_gains, search.look,
                                           count, search.joint, knee_margin_db, max_clip, search.over_of, search.spectra,
                                           search.floors)
            found = _set_found(dev, channels, chosen, splits, reports, goal == "snr")
            if capture is not None:
                x = checked_capture(dev, found, int(capture), max_clip, clip_level, timeout, skip, multi)
                for ch in channels:
                    reports[ch].gain, reports[ch].gain_db = found[ch], dev.get_rx_gain_db(channel=ch)
    finally:
        if started and dev.state["rx"]:
            dev.stop_rx()
    if report:
        found = reports
    found = found if multi else found[channel]
    return found if capture is None else (found, x)

def _set_found(dev, channels, chosen, splits, reports, snr):
    """Set each channel to its gain (or the stages of the split found quietest, not the one the total would be given):
    {channel: the gain it has, as a fraction}"""
    found = {}
    for ch in channels:
        if ch in splits:
            for stage, db in splits[ch].items():
                dev.set_rx_gain_db(db, stage, channel=ch, flush=True)
        else:
            dev.set_rx_gain(units.dB(chosen[ch]), channel=ch, flush=True)
        if snr:
            reports[ch].stages_db = dict(dev.get_rx_gains_db(channel=ch))
        found[ch] = dev.get_rx_gain(channel=ch)
        reports[ch].gain, reports[ch].gain_db = found[ch], dev.get_rx_gain_db(channel=ch)
    return found

def _torn(floor):
    """Whether noise floors ({gain dB: floor}) can't be of one signal: lower at a higher gain, or risen by much more than it
    (looks shorter than the bursts, some in one and some between them)"""
    return any(not -settings.gain.TORN_DB <= floor[b] - floor[a] <= (b - a) + settings.gain.TORN_RISE_DB
               for a in floor for b in floor if b > a)

def snr_gains(dev, channels, steps, ceiling, reports, set_gains, look, count, joint, knee_margin_db, max_clip,
              over_of, spectra, floors):
    """`find_gain(goal="snr")`: below each channel's `ceiling` (dB: the most that doesn't clip, less the headroom), the
    least gain past the noise knee (`gains.noise_knee`), stepped down while that grows distortion
    (`gains.nonlinear_bins`) or compresses the strong signals (`gains.compression`), in two fresh pairs of reads (a
    burst in one read and not the next is neither), no further than `settings.gain.MAX_BACKOFF_DB` below where it
    began. Where strong signals show that SNR still grows past the knee (a band full of signals raises the floor it is
    fitted to), up to where it stops (`gains.plateau`). Then, on a radio with several stages, the split of that gain
    with the least noise (`best_split`). The ladder's steps reuse the clip search's reads (`spectra`, `floors`: {channel:
    {gain in effect: quiet psd, floor}}) that fall near them. Where a channel's floors along the ladder can't be of one
    signal (`_torn`), its bursts are longer than a look: the ladder again,
    and all after it, with looks of `settings.gain.BURST_SECONDS`. Fills in `reports`.
    ({channel: gain dB}, {channel: {stage: dB}}: the splits found, for channels where one beat the radio's own)"""
    search = _SnrSearch(dev, channels, steps, ceiling, reports, set_gains, look, count, joint, knee_margin_db,
                        spectra, floors)
    search.climb_ladder()
    search.fit_knees()
    search.fit_strong_signals()
    search.settle_joint()
    search.back_off()
    final = search.measure(search.chosen)
    if not joint:
        set_gains(search.chosen)   # (a cached `measure` leaves the radio where it last was: `best_split` starts from its split)
    splits = {} if joint else best_split(dev, channels, look, search.count, max_clip, over_of, reports)
    search.report(final, splits)
    return {ch: splits[ch][1] if ch in splits else search.chosen[ch] for ch in channels}, \
        {ch: split for ch, (split, _, _) in splits.items()}

class _SnrSearch:
    """What `snr_gains` finds out, a phase at a time: the noise along a ladder of gains, each channel's knee and spurs, the
    strong signals' plateau and compression, then how far down distortion and compression take the gain"""

    def __init__(self, dev, channels, steps, ceiling, reports, set_gains, look, count, joint, knee_margin_db,
                 spectra, floors):
        self.dev, self.channels, self.steps, self.reports = dev, channels, steps, reports
        self.set_gains, self.look, self.count, self.joint = set_gains, look, count, joint
        self.knee_margin_db, self.spectra, self.floors = knee_margin_db, spectra, floors
        self.rates = {ch: dev.get_rx_sample_rate(ch) or dev.caps.default_rate or 0.0 for ch in channels}
        self.ladder_db = {ch: set() for ch in channels}   # the gains of the ladder (in effect)
        # the noise floor along a ladder of gains, from the least to the ceiling (a gain read already, if one is near)
        self.usable = {ch: [g for g in steps[ch] if g <= ceiling[ch]] for ch in channels}
        self.rungs = max(2, int(settings.gain.LADDER))
        self.ceiling = ceiling
        # what is found, by channel
        self.chosen, self.models, self.spurs, self.knee_at = {}, {}, {}, {}
        self.lowest, self.floor_squeeze, self.tested = {}, {}, {}

    def measure(self, want, cache=True):
        """Each channel's psd at the gains wanted ({channel: dB}): {channel: (gain in effect, psd)}. Without cache, a
        fresh read's `quiet_psd` (what is there all the time), not kept"""
        channels, spectra, floors = self.channels, self.spectra, self.floors
        if cache and all(want[ch] in spectra[ch] for ch in channels):   # (read already, at a gain it can set)
            return {ch: (want[ch], spectra[ch][want[ch]]) for ch in channels}
        got = self.set_gains(want)
        if not cache or not all(got[ch] in spectra[ch] for ch in channels):
            x = self.look(self.count)
            p = np.atleast_2d(gains.quiet_psd(x))   # (what is there all the time: not a burst)
            if not cache:
                return {ch: (got[ch], p[i]) for i, ch in enumerate(channels)}
            floor = np.atleast_1d(gains.quiet_floor(x))
            for i, ch in enumerate(channels):
                spectra[ch][got[ch]], floors[ch][got[ch]] = p[i], float(floor[i])
        return {ch: (got[ch], spectra[ch][got[ch]]) for ch in channels}

    # --- the ladder --- #
    def climb(self):
        usable, spectra, ceiling = self.usable, self.spectra, self.ceiling
        for k in range(self.rungs):
            want = {}
            for ch in self.channels:
                g = usable[ch][round(k * (len(usable[ch]) - 1) / (self.rungs - 1))]
                near = (usable[ch][-1] - usable[ch][0]) / (self.rungs - 1) / 3
                seen = [s for s in spectra[ch] if abs(s - g) <= near and s <= ceiling[ch] and s not in self.ladder_db[ch]]
                want[ch] = min(seen, key=lambda s: abs(s - g)) if k not in (0, self.rungs - 1) and seen else g
            for ch, (got, _) in self.measure(want).items():
                self.ladder_db[ch].add(got)

    def climb_ladder(self):
        """The ladder, and again with longer looks where its floors can't be of one signal"""
        self.climb()
        if any(_torn({g: self.floors[ch][g] for g in self.ladder_db[ch]}) for ch in self.channels):
            longer = min(int(max(self.rates.values()) * settings.gain.BURST_SECONDS), settings.gain.BURST_MOST)
            if longer > self.count:
                self.count = longer   # (`measure`, and all that follows)
                for ch in self.channels:
                    self.spectra[ch].clear(), self.floors[ch].clear(), self.ladder_db[ch].clear()
                self.climb()

    # --- the knee and the spurs --- #
    def fit_knees(self):
        for ch in self.channels:
            floor = {g: self.floors[ch][g] for g in sorted(self.ladder_db[ch])}
            self._knee(ch, floor)
            self._spurs(ch, floor)

    def _knee(self, ch, floor):
        reports, usable = self.reports, self.usable
        # a floor that stops rising at the top is compression, not noise (noise from the front end rises 1 dB/dB there):
        # a band one signal fills, whose floor is the signal. Those steps leave the fit, and cap the gain
        fit = list(floor)
        rise = [(floor[b] - floor[a]) / (b - a) for a, b in zip(fit, fit[1:])]   # (dB/dB of each step)
        last = max((k for k, r in enumerate(rise) if r >= 0.8), default=None)   # the last step rising as noise does
        if last is not None and last + 1 < len(rise) and all(r < 0.5 for r in rise[last + 1:]):
            fit = fit[:last + 2]
        knee_db, post, pre, slope = gains.noise_knee(fit, [floor[g] for g in fit], self.knee_margin_db)
        reports[ch].knee_db, reports[ch].floor_db = knee_db, floor
        self.models[ch] = (post, pre, slope)
        # a knee below the least gain measured (the front end's noise, or a signal filling the band, over the noise after
        # the gain at every gain) shows nothing about the least gains: there a radio's first stages are turned down and
        # its noise figure worsens, which a floor that is a signal doesn't show (an RTL-SDR on an LTE carrier lost 2 dB
        # of SNR at 0 dB). So two steps above the least
        least = fit[0] + 2 * settings.gain.STEP_DB if knee_db < fit[0] else knee_db
        self.chosen[ch] = next((g for g in usable[ch] if g >= least), usable[ch][-1])
        if len(fit) < len(floor):
            above = list(floor)[len(fit)]   # (the first step dropped: how much less than the gain its floor grew)
            self.floor_squeeze[ch] = (above - fit[-1]) - (floor[above] - floor[fit[-1]])
            self.chosen[ch] = min(self.chosen[ch], fit[-1])
        self.knee_at[ch] = self.chosen[ch]

    def _spurs(self, ch, floor):
        """The radio's own spurs: over the floor at the least gain, and no higher a good step above it"""
        spectra = self.spectra
        g0 = min(floor)
        g1 = next((g for g in floor if g >= g0 + 2 * settings.gain.STEP_DB), max(floor))
        self.spurs[ch] = set(gains.fixed_bins(spectra[ch][g0], spectra[ch][g1], g1 - g0, floor[g0],
                                              most=settings.gain.SPUR_RISE).tolist()) if g1 > g0 else set()
        nfft, p0 = len(spectra[ch][g0]), spectra[ch][g0]
        found = sorted(self.spurs[ch])
        runs = np.split(np.asarray(found, int), np.flatnonzero(np.diff(found) > 1) + 1)
        peaks = [int(run[np.argmax(p0[run])]) for run in runs if len(run)]   # (one for each: the window spreads it)
        self.reports[ch].spurs_hz = ((np.asarray(peaks) - nfft // 2) * self.rates[ch] / nfft).tolist()

    # --- the strong signals --- #
    def fit_strong_signals(self):
        """The SNR of the strongest signals itself, where there are any"""
        for ch in self.channels:
            self._strong(ch)

    def _strong(self, ch):
        spectra, floors, chosen, usable, reports = self.spectra, self.floors, self.chosen, self.usable, self.reports
        ladder = sorted(self.ladder_db[ch])
        top, under = ladder[-1], ladder[-2]
        strong = np.setdiff1d(gains.signal_bins(spectra[ch][top], floors[ch][top]), list(self.spurs[ch]))
        # (linear ones: a distortion product grows faster than the gain, and its "SNR" with it)
        rise = spectra[ch][top][strong] - spectra[ch][under][strong]
        strong = strong[rise <= 1.2 * (top - under) + 1.0]
        if len(strong) < 3:
            return
        snr = {g: float(np.median(spectra[ch][g][strong])) - floors[ch][g] for g in ladder}
        reports[ch].signal_db = snr
        plateau = gains.plateau(list(snr), list(snr.values()), settings.gain.PLATEAU_DB, self.models[ch][2])
        if plateau > chosen[ch]:
            chosen[ch] = next((g for g in usable[ch] if g >= plateau), usable[ch][-1])
        # a front end that compresses doesn't clip (it saturates short of full scale), and its floor stops rising
        # with the signal: past the first step of the ladder where the strong signals grow well under the gain (3x
        # the loop's test: one read each, over a long step), the gain is no use. The loop below finds where in the
        # step it begins, from the top of it down to the bottom
        for g_lo, g_hi in zip(ladder, ladder[1:]):
            clear = strong[spectra[ch][g_lo][strong] > floors[ch][g_lo] + 15]   # (out of the noise at both)
            less = gains.compression(spectra[ch][g_lo], spectra[ch][g_hi], g_hi - g_lo, clear)
            if less is not None and less > 3 * settings.gain.COMPRESS_DB:
                reports[ch].compression_db = less
                chosen[ch] = min(chosen[ch], g_hi)
                self.lowest[ch] = min(g_lo - settings.gain.STEP_DB, chosen[ch] - settings.gain.MAX_BACKOFF_DB)
                break

    def settle_joint(self):
        if self.joint:   # one gain for all: the one past every channel's knee
            top = max(self.chosen.values())
            self.chosen = {ch: max([g for g in self.usable[ch] if g <= top] or self.usable[ch][:1])
                           for ch in self.channels}

    # --- distortion and compression --- #
    def _step_below(self, ch, g):
        """The highest setting at least `settings.gain.STEP_DB` below `g` (None: there is none)"""
        lower = [s for s in self.steps[ch] if s <= g - settings.gain.STEP_DB]
        return lower[-1] if lower else None

    def _offsets_hz(self, ch, bins, nfft):
        return ((np.asarray(bins) - nfft // 2) * self.rates[ch] / nfft).tolist()

    def _nonlinear(self, lower, active):
        """For each of the `active` channels, from two pairs of reads at `lower` and `chosen`: (gain in effect, the bins
        that grew faster than the gain, nfft, how much less than the gain the strong signals grew (None: there are
        none), whether that is compression (over `settings.gain.COMPRESS_DB` and the two pairs' difference))"""
        pairs = [(self.measure(lower, cache=False), self.measure(self.chosen, cache=False)) for _ in range(2)]
        out = {}
        for ch in active:
            (g_lo, lo1), (g_hi, hi1) = pairs[0][0][ch], pairs[0][1][ch]
            lo2, hi2 = pairs[1][0][ch][1], pairs[1][1][ch][1]
            step = g_hi - g_lo
            scatter = np.maximum(np.abs(hi1 - hi2), np.abs(lo1 - lo2))   # what each bin does by itself
            grew = set(np.asarray(gains.nonlinear_bins((lo1 + lo2) / 2, (hi1 + hi2) / 2, step, scatter_db=scatter)
                                  if step > 0 else []).tolist())
            hi = (hi1 + hi2) / 2
            strong = np.setdiff1d(gains.signal_bins(hi, gains.noise_floor(hi)), list(grew | self.spurs[ch]))
            each = [gains.compression(lo, hi, step, strong) for lo, hi in ((lo1, hi1), (lo2, hi2))] if step > 0 else []
            less = None if not each or None in each else float(np.mean(each))
            squeezed = less is not None and less > settings.gain.COMPRESS_DB + abs(each[0] - each[1])
            out[ch] = (g_hi, grew, len(hi1), less, squeezed)
        return out

    def _confirmed(self, lower, active):
        """`_nonlinear`, and again where it shows something: it is there every time, a moment's change isn't"""
        seen = self._nonlinear(lower, active)
        if any(seen[ch][1] or seen[ch][4] for ch in active):
            again = self._nonlinear(lower, active)
            seen = {ch: (g, bins & again[ch][1], n, less, squeezed and again[ch][4])
                    for ch, (g, bins, n, less, squeezed) in seen.items()}
        return seen

    def back_off(self):
        """Distortion and compression: what grows faster than the gain, and strong signals growing slower, from a step
        below to the gain chosen, in two pairs of reads; down to `MAX_BACKOFF_DB` below the knee's gain (or the strong
        signals' plateau, if lower), or the bottom of the ladder's step where they compress"""
        channels, steps, reports = self.channels, self.steps, self.reports
        for ch in channels:
            self.lowest.setdefault(ch, min(self.chosen[ch], self.knee_at[ch]) - settings.gain.MAX_BACKOFF_DB)
        done = set()
        while True:
            below = {ch: self._step_below(ch, self.chosen[ch]) for ch in channels}
            active = [ch for ch in channels if ch not in done and below[ch] is not None]
            if not active:
                break
            lower = {ch: below[ch] if ch in active else self.chosen[ch] for ch in channels}
            seen = self._confirmed(lower, active)
            down = []
            for ch in active:
                g_hi, grew, nfft, less, squeezed = seen[ch]
                reports[ch].nonlinear_hz = self._offsets_hz(ch, sorted(grew), nfft)
                reports[ch].compression_db = less
                self.tested[ch] = g_hi
                if (grew or squeezed) and below[ch] >= self.lowest[ch]:
                    down.append(ch)
                else:
                    done.add(ch)
            if not down:
                break
            if self.joint:   # one gain for all: the highest step below that every channel can make, and each looked at again
                least = min(below[ch] for ch in down)
                self.chosen = {ch: max([g for g in steps[ch] if g <= least] or steps[ch][:1]) for ch in channels}
                done = set()
            else:
                self.chosen.update({ch: below[ch] for ch in down})

    # --- what it found --- #
    def report(self, final, splits):
        """Fill in each channel's report from the gain it ends at (`final`, and the split found: `splits`)"""
        dev, reports = self.dev, self.reports
        for ch in self.channels:
            post, pre, slope = self.models[ch]
            g, p = final[ch]
            if ch in splits:
                g, p = splits[ch][1], splits[ch][2]
            if self.tested.get(ch) != g:   # (distortion seen at another gain is not this one's)
                reports[ch].nonlinear_hz, reports[ch].compression_db = [], None
            if reports[ch].compression_db is None:   # (none measured on signals: the floor's own, where it compressed)
                reports[ch].compression_db = self.floor_squeeze.get(ch)
            # (more gain all SNR: the ceiling is the best there is, and what it gives up is unknown)
            reports[ch].snr_loss_db = gains.snr_loss(g, post, pre, slope) if np.isfinite(pre) else None
            reports[ch].dc_db = gains.dc_level(p)
            if reports[ch].nonlinear_hz:
                dev.log.info("find_gain: channel %s shows distortion at %s Hz even at %g dB", ch,
                             ", ".join(f"{f:+.0f}" for f in reports[ch].nonlinear_hz[:5]), g)
            if (reports[ch].compression_db or 0) > settings.gain.COMPRESS_DB:
                dev.log.info("find_gain: channel %s compresses %.1f dB even at %g dB", ch, reports[ch].compression_db, g)
            if reports[ch].dc_db > settings.gain.DC_HINT_DB and not getattr(dev, "dc_correction", True):
                dev.log.info("find_gain: channel %s has DC %.0f dB over the floor, which gain doesn't remove: dc_correction "
                             "= True, or tune off the signal (sweep(offset=))", ch, reports[ch].dc_db)

def best_split(dev, channels, look, count, max_clip, over_of, reports):
    """Of the ways each channel's stages can make the gain they are set to (`gains.splits_near`), none more than the
    radio's own split of it makes, the one with the least noise for the gain (the floor less the gain: the noise
    referred to the antenna), among those that don't clip. The gain is the one the strong signals show, against the
    radio's own split (a stage gives more or less than it says: an 11 dB amplifier about 14), or the nominal
    one where there are none. The
    radio's own split stays unless it is noisier than that by more than `settings.gain.SPLIT_TOL_DB`; then, of the
    splits within the tolerance of the quietest, the one with the least gain ahead of the last stage (the most linear),
    if it is quieter again when both are read afresh.
    Gain in the stages nearer the antenna lowers the noise figure until the antenna's own noise dominates (a busy
    band): there it buys nothing, and the radio's split stays. As that is the shape of it (in order of gain in front, the
    noise falls, then holds), the ends are read and the rest bisected: about 6 reads of `count` for 12 candidates.
    Fills in reports' `split_db`. {channel: (split, total dB, psd)} for the channels whose split is to change"""
    own = {ch: dev.get_rx_gains_db(channel=ch) for ch in channels}
    # (none that adds gain: it would look quieter for it where noise after the gain dominates)
    candidates = {ch: [own[ch]] + [c for c in gains.splits_near(dev.rx_gain_stages(ch), sum(own[ch].values()),
                                                                settings.gain.SPLITS, at_most=True) if c != own[ch]]
                  for ch in channels}
    if all(len(c) < 2 for c in candidates.values()):
        return {}
    tried = {ch: {} for ch in channels}   # index -> (noise referred to the antenna [dB], split, total, psd)
    tol = settings.gain.SPLIT_TOL_DB
    ref = {}   # channel -> (its own split's psd, the strong signals' bins in it)

    def gain_over_own(ch, k, p):
        """dB more gain than the radio's own split that candidate `k`, read as `p`, has"""
        nominal = float(sum(candidates[ch][k].values()) - sum(own[ch].values()))
        p0, bins = ref[ch]
        if len(bins) < 3:
            return nominal
        shown = float(np.median(p[bins] - p0[bins]))
        return shown if abs(shown - nominal) <= settings.gain.SPLIT_TRUST_DB else nominal   # (else the signals changed)

    def run(want):
        """Read with each channel's candidate `want[ch]` (an index; the others at their own split) and keep the
        comparable ones (a read is of every channel at once)"""
        for ch in channels:
            for stage, db in (candidates[ch][want[ch]] if ch in want else own[ch]).items():
                dev.set_rx_gain_db(db, stage, channel=ch, flush=True)
        x = np.atleast_2d(look(count))
        over = over_of(x)   # (the input's too, with a DDC)
        p, floor = np.atleast_2d(gains.quiet_psd(x)), np.atleast_1d(gains.quiet_floor(x))
        for i, ch in enumerate(channels):
            if ch in want:
                k = want[ch]
                total = float(sum(candidates[ch][k].values()))
                if k == 0:
                    ref[ch] = (p[i], gains.signal_bins(p[i], float(floor[i])))
                if k == 0 or over[i] <= max_clip:
                    noise_db = float(floor[i]) - sum(own[ch].values()) - gain_over_own(ch, k, p[i])
                    tried[ch][k] = (noise_db, candidates[ch][k], total, p[i])

    def quietest(ch):
        return min(t[0] for t in tried[ch].values())

    # the radio's own, and the most gain in front (the quietest, where gain in front lowers the noise figure); then,
    # where the own is noisier than that, the least gain in front within the tolerance, bisecting the candidates in
    # between (in order of gain in front, the noise falls and then holds)
    several = [ch for ch in channels if len(candidates[ch]) > 1]
    run({ch: 0 for ch in several})
    top = {ch: len(candidates[ch]) - 1 for ch in several}
    run(top)
    while True:   # one that clips doesn't count: the next with less gain in front
        again = {ch: top[ch] - 1 for ch in several if top[ch] not in tried[ch] and top[ch] > 1}
        if not again:
            break
        top.update(again)
        run(again)
    lo = {ch: 0 for ch in several if tried[ch][0][0] > quietest(ch) + tol}   # (index 0 is the own: none of the rest)
    hi = {ch: top[ch] for ch in lo}
    while True:
        mid = {ch: (lo[ch] + hi[ch]) // 2 for ch in lo if hi[ch] - lo[ch] > 1}
        if not mid:
            break
        run(mid)
        for ch, k in mid.items():
            if k in tried[ch] and tried[ch][k][0] <= quietest(ch) + tol:
                hi[ch] = k
            else:
                lo[ch] = k
    front = lambda ch, k: sum(list(candidates[ch][k].values())[:-1])
    picked = {}   # channel -> the candidate to change to
    for ch in several:
        reports[ch].split_db = 0.0
        least = quietest(ch)
        if tried[ch][0][0] > least + tol:
            picked[ch] = min((k for k, t in tried[ch].items() if t[0] <= least + tol),
                             key=lambda k: (front(ch, k), tried[ch][k][0]))
    found = {}
    if picked:   # again, against a fresh read of the radio's own: a signal that changed between two reads is not a quieter split
        for ch, k in picked.items():
            del tried[ch][k]
        run(dict.fromkeys(picked, 0))
        run(picked)
    for ch, k in picked.items():
        if k in tried[ch] and tried[ch][0][0] - tried[ch][k][0] > tol:
            _, split, total, p = tried[ch][k]
            reports[ch].split_db = tried[ch][0][0] - tried[ch][k][0]
            found[ch] = (split, total, p)
    return found

def checked_capture(dev, found, count, max_clip, clip_level, timeout, skip, multi):
    """`find_gain(capture=)`: `count` samples of each channel of `found` ({channel: fraction}, updated), stepping down
    the ones that clip and reading again. Receiving already"""
    channels = tuple(found)
    joint = multi and dev.caps.shared.get("gain", "channel") != "channel"
    steps = {ch: gains.settings_of(dev.rx_gain_stages(ch)) for ch in channels}
    dev.set_rx_overload_level(clip_level)
    while True:
        if skip:
            dev.read(int(skip), timeout=timeout, channel=channels if multi else channels[0])
        _count_input_from_here(dev, channels, channels if multi else channels[0], timeout)
        x = dev.read(count, timeout=timeout, channel=channels if multi else channels[0])
        over = gains.clip_share(np.atleast_2d(x), clip_level)
        seen = dev.take_rx_overload(channels)
        over = (over if seen is None else np.maximum(over, seen)).tolist()
        if joint:
            over = [max(over)] * len(over)
        lowered = False
        for ch, share in zip(channels, over):
            now = dev.get_rx_gain_db(channel=ch)
            below = [g for g in steps[ch] if g < now - 1e-6]
            if share > max_clip and below:
                dev.set_rx_gain(units.dB(below[-1]), channel=ch, flush=True)
                found[ch] = dev.get_rx_gain(channel=ch)
                lowered = dev.get_rx_gain_db(channel=ch) < now or lowered
        if not lowered:
            return x
