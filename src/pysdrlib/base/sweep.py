"""`Device.sweep`: the tiles of a span, read one retune after another"""
import dataclasses

import numpy as np

from .. import err
from .. import units
from . import gain as gains
from . import settings
from .gainsearch import AUTO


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

class _Tally:
    """A tile read in blocks for `sweep(reduce=)`: `reduce` gets an iterator of the blocks (shifted back by the offset, as a tile
    is) and returns what the sweep yields in place of the samples; what the blocks clipped and the tile's `RxMeta` are kept here"""
    def __init__(self, dev, channel, off, count, block, reduce, level):
        self.dev, self.channel, self.off, self.count, self.block, self.reduce, self.level = dev, channel, off, int(count), block, reduce, level
        self.clip, self.judged, self.meta = 0.0, 0.0, None   # (the share at full scale, `RxMeta.clip`; the share at `level`, which judges the step)

    def blocks(self, timeout, on_drop):
        dev, done, clipped, judged = self.dev, 0, 0.0, 0.0
        while done < self.count:
            n = min(self.block, self.count - done)
            x, m = dev.read(n, timeout=timeout, meta=True, channel=self.channel, on_drop="raise" if on_drop else None)
            if self.meta is None:
                self.meta = dataclasses.replace(m, count=self.count, freq=m.freq - self.off)
            clipped += gains.clip_fraction(x) * n
            judged += gains.clip_fraction(x, self.level) * n
            if self.off:
                up = -self.off if dev.get_rx_inverted(self.channel) else self.off
                x = x * np.exp(2j * np.pi * up / m.rate * (done + np.arange(n))).astype(np.complex64)
            done += n
            self.clip, self.judged = clipped / done, judged / done
            yield x

    def read(self, timeout, on_drop, retries, tuned):
        for attempt in range(int(retries) + 1 if on_drop == "retry" else 1):
            self.meta, self.clip, self.judged = None, 0.0, 0.0
            try:
                blocks = self.blocks(timeout, on_drop)
                result = self.reduce(blocks)
                for _ in blocks:   # (what reduce left unread: the tile is read whole, and judged)
                    pass
                return result, self.meta
            except err.Dropped as e:
                if on_drop != "retry" or attempt == int(retries):
                    raise
                self.dev.log.debug("sweep at %g Hz lost %d samples: capturing it again", tuned, e.lost)

def sweep(dev, start, stop, step, count, timeout, meta, channel, repeat, offset, skip, on_drop, retries, gain, like=None, find=None, keep=None,
          reduce=None, block=None):
    """`Device.sweep`"""
    if on_drop not in (None, "raise", "retry"):
        raise ValueError(f"on_drop is None, 'raise' or 'retry', not {on_drop!r}")
    if block is not None and reduce is None:
        raise ValueError("sweep: block is the size of the pieces `reduce` is given: give reduce")
    block = int(settings.sweep.BLOCK if block is None else block)
    if block < 1:
        raise ValueError(f"sweep: block is at least 1 sample, not {block}")
    freqs = _sweep_freqs(dev, start, stop, step, channel)
    if like is not None:
        gain = _like(dev, like, channel, gain)
    found = dev.get_rx_freq(channel)   # (where the radio was tuned: put back when the sweep ends)
    started = not dev.state["rx"]
    if started:
        dev.start_rx(channels=None if channel in dev.rx_channels else (channel,))
    elif channel not in dev.rx_channels:   # (a stream that doesn't carry the channel: it does now)
        dev.set_rx_channels([*dev.rx_channels, channel])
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
                if reduce is not None:
                    tally = _Tally(dev, channel, off, count, block, reduce, find.get("clip_level", gains.CLIP_LEVEL))
                    x, m = tally.read(timeout, on_drop, retries, tuned)
                else:
                    tally = None
                    x, m = _read_step(dev, count, timeout, channel, on_drop, retries, tuned)
                if auto or keeping:   # (what is returned is checked, not only what the search read)
                    x, m = _unclipped(dev, x, m, keeping, tiles, find, (count, timeout, channel, on_drop, retries, tuned, skip), tally)
                tiles += 1
                if tally is not None:
                    clip, m = tally.clip, tally.meta   # (the blocks were shifted as they were read)
                else:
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
        _put_back(dev, found, channel)

def _put_back(dev, freq, channel):
    """The radio tuned where it was before the sweep (the antenna follows the frequency again where it is automatic; a stream
    that goes on skips the settling, `flush`, as at any retune). A failure is logged: it must not hide what ended the sweep"""
    if freq is None or not dev.state["open"] or dev.get_rx_freq(channel) == freq:
        return
    try:
        dev.set_rx_freq(freq, channel=channel, flush=dev.state["rx"])
    except Exception as e:
        dev.log.warning("sweep: the radio could not be tuned back to %g Hz: %s", freq, e)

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

def _unclipped(dev, x, m, keeping, tiles, find, read_args, tally=None):
    """A tile with its gain stepped down (`settings.sweep.STEP_DB`, or the kept step) and read again while it clips; with `keeping`, every
    `up_every` tiles a step up is tried and kept where that tile doesn't clip. Returns (samples, meta)"""
    count, timeout, channel, on_drop, retries, tuned, skip = read_args
    max_clip = find.get("max_clip", gains.MAX_CLIP)
    level = find.get("clip_level", gains.CLIP_LEVEL)
    step = float(keeping["step_db"]) if keeping else settings.sweep.STEP_DB

    def clips(y):
        if tally is not None:   # (the blocks were counted as they were read: `reduce` made the samples into something else)
            return tally.judged > max_clip
        return gains.clip_fraction(y, level) > max_clip

    def again(db):
        dev.set_rx_gain(units.dB(db), channel=channel, flush=True)
        if skip:
            dev.read(int(skip), timeout=timeout, channel=channel)
        if tally is not None:
            return tally.read(timeout, on_drop, retries, tuned)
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
