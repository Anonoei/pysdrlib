"""The algorithms over a device's public calls: `Device.sweep` and `Device.find_gain` (documented there)"""
import dataclasses

import numpy as np

from .. import err
from .. import units
from . import gain as gains

def sweep(dev, start, stop, step, count, timeout, meta, channel, repeat, offset, skip, on_drop, retries, gain):
    """`Device.sweep`"""
    if on_drop not in (None, "raise", "retry"):
        raise ValueError(f"on_drop is None, 'raise' or 'retry', not {on_drop!r}")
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
    started = not dev.state["rx"]
    if started:
        dev.start_rx(channels=None if channel in dev.rx_channels else (channel,))
    shift, shift_of = None, None
    auto = isinstance(gain, str) and gain == "auto"
    try:
        if gain is not None and not auto:
            dev.set_rx_gain(gain, channel=channel, flush=True)
        while True:
            for f in freqs:
                tuned = dev.set_rx_freq(float(f) + offset, channel=channel, flush=True) - offset
                if auto:
                    dev.find_gain(channel=channel, timeout=timeout, skip=skip)
                if skip:
                    dev.read(int(skip), timeout=timeout, channel=channel)
                for attempt in range(int(retries) + 1 if on_drop == "retry" else 1):
                    try:
                        x, m = dev.read(count, timeout=timeout, meta=True, channel=channel,
                                         on_drop="raise" if on_drop else None)
                        break
                    except err.Dropped as e:
                        if on_drop != "retry" or attempt == int(retries):
                            raise
                        dev.log.debug("sweep at %g Hz lost %d samples: capturing it again", tuned, e.lost)
                if offset:
                    # the signal at `tuned` sat at -offset (+offset where the chain mirrors the spectrum)
                    up = -offset if dev.get_rx_inverted(channel) else offset
                    if shift is None or len(shift) != count or shift_of != (up, m.rate):
                        shift_of = (up, m.rate)
                        shift = np.exp(2j * np.pi * up / m.rate * np.arange(count)).astype(np.complex64)
                    x *= shift   # bring it to the middle
                    m = dataclasses.replace(m, freq=m.freq - offset)
                if meta:
                    m = dataclasses.replace(m, gain_db=dev.get_rx_gain_db(channel=channel))
                yield (tuned, x, m) if meta else (tuned, x)
            if not repeat:
                break
    finally:
        if started and dev.state["rx"]:
            dev.stop_rx()

def find_gain(dev, channel, count, max_clip, clip_level, headroom_db, confirm, timeout, skip, capture):
    """`Device.find_gain`"""
    multi = not np.isscalar(channel)
    channels = tuple(channel) if multi else (channel,)
    if dev.state["rx"] and not set(channels) <= set(dev.rx_channels):
        raise err.InvalidValue(f"find_gain: channels {list(channels)} aren't all receiving (rx_channels "
                               f"{list(dev.rx_channels)}): stop_rx() first, or start_rx(channels=...) with them")
    for ch in channels:
        if dev.get_rx_gain_mode(ch) != "manual":
            dev.set_rx_gain_mode("manual", ch)
    joint = multi and dev.caps.shared.get("gain", "channel") != "channel"
    target = channels if multi else channel
    confirm = 4 * int(count) if confirm is None else int(confirm)
    steps = {ch: gains.settings_of(dev.rx_gain_stages(ch)) for ch in channels}
    measured = {ch: {} for ch in channels}   # gain in effect [dB] -> share of samples clipping

    def clipping(want, n, cache=True):
        """Set each channel's gain (dB), and the share of `n` samples clipping, by channel. With cache, a gain a
        channel already got is not read again (several settings asked for can come out the same)"""
        got = {}
        for ch, g in want.items():
            dev.set_rx_gain(units.dB(g), channel=ch, flush=True)
            got[ch] = dev.get_rx_gain_db(channel=ch)
        if cache and all(got[ch] in measured[ch] for ch in channels):
            return {ch: measured[ch][got[ch]] for ch in channels}
        if skip:
            dev.read(int(skip), timeout=timeout, channel=target)
        x = np.atleast_2d(dev.read(int(n), timeout=timeout, channel=target))
        over = gains.clip_fraction(x, clip_level).tolist()
        share = dict(zip(channels, [max(over)] * len(over) if joint else over))
        if cache:
            for ch in channels:
                measured[ch][got[ch]] = share[ch]
        return share

    started = not dev.state["rx"]
    if started:
        dev.start_rx(channels=None if channels == (0,) and 0 in dev.rx_channels else channels)
    try:
        with gains.quiet_rounding():
            lo = dict.fromkeys(channels, -1)                          # index of the highest setting known not to clip
            hi = {ch: len(steps[ch]) for ch in channels}              # ... of the lowest known to clip
            share = clipping({ch: steps[ch][-1] for ch in channels}, count)
            for ch in channels:
                if share[ch] <= max_clip:
                    lo[ch] = len(steps[ch]) - 1
                else:
                    hi[ch] = len(steps[ch]) - 1
            while any(hi[ch] - lo[ch] > 1 for ch in channels):
                mid = {ch: (lo[ch] + hi[ch]) // 2 if hi[ch] - lo[ch] > 1 else max(lo[ch], 0) for ch in channels}
                share = clipping({ch: steps[ch][mid[ch]] for ch in channels}, count)
                for ch in channels:
                    if hi[ch] - lo[ch] > 1:
                        if share[ch] <= max_clip:
                            lo[ch] = mid[ch]
                        else:
                            hi[ch] = mid[ch]
            at = {ch: max(lo[ch], 0) for ch in channels}
            while confirm:   # a longer look: a window can miss a burst
                share = clipping({ch: steps[ch][at[ch]] for ch in channels}, confirm, cache=False)
                down = [ch for ch in channels if share[ch] > max_clip and at[ch] > 0]
                if not down:
                    break
                for ch in down:
                    at[ch] -= 1
            found = {}
            for ch in channels:
                if lo[ch] < 0:
                    dev.log.warning("find_gain: channel %s clips even at the lowest gain", ch)
                gain = steps[ch][at[ch]]
                if headroom_db:
                    gain = max([g for g in steps[ch] if g <= gain - headroom_db] or [steps[ch][0]])
                dev.set_rx_gain(units.dB(gain), channel=ch, flush=True)
                found[ch] = dev.get_rx_gain(channel=ch)
            if capture is not None:
                x = checked_capture(dev, found, int(capture), max_clip, clip_level, timeout, skip, multi)
    finally:
        if started and dev.state["rx"]:
            dev.stop_rx()
    found = found if multi else found[channel]
    return found if capture is None else (found, x)

def checked_capture(dev, found, count, max_clip, clip_level, timeout, skip, multi):
    """`find_gain(capture=)`: `count` samples of each channel of `found` ({channel: fraction}, updated), stepping down
    the ones that clip and reading again. Receiving already"""
    channels = tuple(found)
    joint = multi and dev.caps.shared.get("gain", "channel") != "channel"
    steps = {ch: gains.settings_of(dev.rx_gain_stages(ch)) for ch in channels}
    while True:
        if skip:
            dev.read(int(skip), timeout=timeout, channel=channels if multi else channels[0])
        x = dev.read(count, timeout=timeout, channel=channels if multi else channels[0])
        over = gains.clip_fraction(np.atleast_2d(x), clip_level).tolist()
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
