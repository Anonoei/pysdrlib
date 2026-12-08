"""The algorithms over a device's public calls: `Device.sweep` and `Device.find_gain` (documented there)"""
import dataclasses

import numpy as np

from .. import err
from .. import units
from . import gain as gains
from . import settings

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
    auto = isinstance(gain, str) and gain in AUTO
    try:
        if gain is not None and not auto:
            dev.set_rx_gain(gain, channel=channel, flush=True)
        while True:
            for f in freqs:
                tuned = dev.set_rx_freq(float(f) + offset, channel=channel, flush=True) - offset
                if auto:
                    dev.find_gain(channel=channel, timeout=timeout, skip=skip, goal=AUTO[gain])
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

# What `set_rx_gain` (and `sweep(gain=)`, `initialize(rx_gain=)`, `record --rx-gain`) take for `find_gain`: its goal
AUTO = {"auto": "clip", "auto-snr": "snr"}
GOALS = ("clip", "snr")

def find_gain(dev, channel, count, max_clip, clip_level, headroom_db, confirm, timeout, skip, capture, goal="clip",
              report=False, knee_margin_db=6.0):
    """`Device.find_gain`"""
    if goal not in GOALS:
        raise err.InvalidValue(f"find_gain: goal is one of {', '.join(GOALS)}, not {goal!r}")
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

    def set_gains(want):
        """Set each channel's gain (dB): {channel: the gain in effect}"""
        got = {}
        for ch, g in want.items():
            dev.set_rx_gain(units.dB(g), channel=ch, flush=True)
            got[ch] = dev.get_rx_gain_db(channel=ch)
        return got

    def look(n):
        """`n` samples of every channel, (channels, n), after `skip`"""
        if skip:
            dev.read(int(skip), timeout=timeout, channel=target)
        return np.atleast_2d(dev.read(int(n), timeout=timeout, channel=target))

    def clipping(want, n, cache=True):
        """Set each channel's gain (dB), and the share of `n` samples clipping, by channel. With cache, a gain a
        channel already got is not read again (several settings asked for can come out the same)"""
        got = set_gains(want)
        if cache and all(got[ch] in measured[ch] for ch in channels):
            return {ch: measured[ch][got[ch]] for ch in channels}
        x = look(n)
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
            found, chosen, clip_db = {}, {}, {}
            for ch in channels:
                if lo[ch] < 0:
                    dev.log.warning("find_gain: channel %s clips even at the lowest gain", ch)
                gain = clip_db[ch] = steps[ch][at[ch]]
                if headroom_db:
                    gain = max([g for g in steps[ch] if g <= gain - headroom_db] or [steps[ch][0]])
                chosen[ch] = gain
            reports = {ch: gains.GainReport(0.0, 0.0, clip_db[ch]) for ch in channels}
            splits = {}
            if goal == "snr":
                chosen, splits = snr_gains(dev, channels, steps, chosen, reports, set_gains, look, count, joint,
                                           knee_margin_db, max_clip, clip_level)
            for ch in channels:
                if ch in splits:   # (the split found quietest, not the one the total would be given)
                    for stage, db in splits[ch].items():
                        dev.set_rx_gain_db(db, stage, channel=ch, flush=True)
                else:
                    dev.set_rx_gain(units.dB(chosen[ch]), channel=ch, flush=True)
                if goal == "snr":
                    reports[ch].stages_db = dict(dev.get_rx_gains_db(channel=ch))
                found[ch] = dev.get_rx_gain(channel=ch)
                reports[ch].gain, reports[ch].gain_db = found[ch], dev.get_rx_gain_db(channel=ch)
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

def snr_gains(dev, channels, steps, ceiling, reports, set_gains, look, count, joint, knee_margin_db, max_clip,
              clip_level):
    """`find_gain(goal="snr")`: below each channel's `ceiling` (dB: the most that doesn't clip, less the headroom), the
    least gain past the noise knee (`gains.noise_knee`), stepped down while that grows distortion
    (`gains.nonlinear_bins`, in two fresh pairs of reads: a burst in one read and not the next is no distortion), no
    further than `settings.gain.MAX_BACKOFF_DB` below where it began. Where strong signals show that SNR still grows
    past the knee (a band full of signals raises the floor it is fitted to), up to where it stops. Then, on a radio with
    several stages, the split of that gain with the least noise (`best_split`). Fills in `reports`.
    ({channel: gain dB}, {channel: {stage: dB}}: the splits found, for channels where one beat the radio's own)"""
    rates = {ch: dev.get_rx_sample_rate(ch) or dev.caps.default_rate or 0.0 for ch in channels}
    spectra = {ch: {} for ch in channels}   # gain in effect [dB] -> quiet psd (the ladder's)
    floors = {ch: {} for ch in channels}    # gain in effect [dB] -> noise floor (the quietest part of the read)

    def measure(want, cache=True):
        """Each channel's psd at the gains wanted ({channel: dB}): {channel: (gain in effect, psd)}. Not cached: a fresh
        read's `quiet_psd` (what is there all the time)"""
        got = set_gains(want)
        if not cache or not all(got[ch] in spectra[ch] for ch in channels):
            x = look(count)
            if not cache:
                p = np.atleast_2d(gains.quiet_psd(x))
                return {ch: (got[ch], p[i]) for i, ch in enumerate(channels)}
            p = np.atleast_2d(gains.quiet_psd(x))   # (what is there all the time: not a burst)
            floor = np.atleast_1d(gains.quiet_floor(x))
            for i, ch in enumerate(channels):
                spectra[ch][got[ch]], floors[ch][got[ch]] = p[i], float(floor[i])
        return {ch: (got[ch], spectra[ch][got[ch]]) for ch in channels}

    # the noise floor along a ladder of gains, from the least to the ceiling
    usable = {ch: [g for g in steps[ch] if g <= ceiling[ch]] for ch in channels}
    ladder = max(2, int(settings.gain.LADDER))
    for k in range(ladder):
        measure({ch: usable[ch][round(k * (len(usable[ch]) - 1) / (ladder - 1))] for ch in channels})
    chosen, models = {}, {}
    for ch in channels:
        floor = dict(sorted(floors[ch].items()))
        knee_db, post, pre, slope = gains.noise_knee(list(floor), list(floor.values()), knee_margin_db)
        reports[ch].knee_db, reports[ch].floor_db = knee_db, floor
        models[ch] = (post, pre, slope)
        chosen[ch] = next((g for g in usable[ch] if g >= knee_db), usable[ch][-1])
    for ch in channels:   # the SNR of the strongest signals itself, where there are any
        ladder_db = sorted(spectra[ch])
        top, under = ladder_db[-1], ladder_db[-2]
        strong = gains.signal_bins(spectra[ch][top], floors[ch][top])
        # (linear ones: a distortion product grows faster than the gain, and its "SNR" with it)
        rise = spectra[ch][top][strong] - spectra[ch][under][strong]
        strong = strong[rise <= 1.2 * (top - under) + 1.0]
        if len(strong) >= 3:
            snr = {g: float(np.median(p[strong])) - floors[ch][g] for g, p in sorted(spectra[ch].items())}
            reports[ch].signal_db = snr
            plateau = gains.plateau(list(snr), list(snr.values()), settings.gain.PLATEAU_DB)
            if plateau > chosen[ch]:
                chosen[ch] = next((g for g in usable[ch] if g >= plateau), usable[ch][-1])
    if joint:   # one gain for all: the one past every channel's knee
        top = max(chosen.values())
        chosen = {ch: max([g for g in usable[ch] if g <= top] or usable[ch][:1]) for ch in channels}

    def step_below(ch, g):
        """The highest setting at least `settings.gain.STEP_DB` below `g` (None: there is none)"""
        lower = [s for s in steps[ch] if s <= g - settings.gain.STEP_DB]
        return lower[-1] if lower else None

    def offsets_hz(ch, bins, nfft):
        return ((np.asarray(bins) - nfft // 2) * rates[ch] / nfft).tolist()

    def nonlinear(lower, active):
        """For each of the `active` channels, (gain in effect, the bins that grew faster than the gain, nfft), from
        two pairs of reads at `lower` and `chosen`"""
        pairs = [(measure(lower, cache=False), measure(chosen, cache=False)) for _ in range(2)]
        out = {}
        for ch in active:
            (g_lo, lo1), (g_hi, hi1) = pairs[0][0][ch], pairs[0][1][ch]
            lo2, hi2 = pairs[1][0][ch][1], pairs[1][1][ch][1]
            scatter = np.maximum(np.abs(hi1 - hi2), np.abs(lo1 - lo2))   # what each bin does by itself
            grew = (gains.nonlinear_bins((lo1 + lo2) / 2, (hi1 + hi2) / 2, g_hi - g_lo, scatter_db=scatter)
                    if g_hi > g_lo else [])
            out[ch] = (g_hi, set(np.asarray(grew).tolist()), len(hi1))
        return out

    # distortion: what grows faster than the gain, from a step below to the gain chosen, in two pairs of reads
    start, done, tested = dict(chosen), set(), {}
    while True:
        below = {ch: step_below(ch, chosen[ch]) for ch in channels}
        active = [ch for ch in channels if ch not in done and below[ch] is not None]
        if not active:
            break
        lower = {ch: below[ch] if ch in active else chosen[ch] for ch in channels}
        seen = nonlinear(lower, active)
        if any(seen[ch][1] for ch in active):   # again: distortion is there every time, a moment's change isn't
            again = nonlinear(lower, active)
            seen = {ch: (g, bins & again[ch][1], n) for ch, (g, bins, n) in seen.items()}
        down = []
        for ch in active:
            g_hi, grew, nfft = seen[ch]
            reports[ch].nonlinear_hz = offsets_hz(ch, sorted(grew), nfft)
            tested[ch] = g_hi
            if grew and below[ch] >= start[ch] - settings.gain.MAX_BACKOFF_DB:
                down.append(ch)
            else:
                done.add(ch)
        if not down:
            break
        if joint:   # one gain for all: the highest step below that every channel can make, and each looked at again
            least = min(below[ch] for ch in down)
            chosen = {ch: max([g for g in steps[ch] if g <= least] or steps[ch][:1]) for ch in channels}
            done = set()
        else:
            chosen.update({ch: below[ch] for ch in down})
    final = measure(chosen)
    splits = {} if joint else best_split(dev, channels, chosen, look, count, max_clip, clip_level, reports)
    for ch in channels:
        post, pre, slope = models[ch]
        g, p = final[ch]
        if ch in splits:
            g, p = splits[ch][1], splits[ch][2]
        if tested.get(ch) != g:   # (distortion seen at another gain is not this one's)
            reports[ch].nonlinear_hz = []
        # (more gain all SNR: the ceiling is the best there is, and what it gives up is unknown)
        reports[ch].snr_loss_db = gains.snr_loss(g, post, pre, slope) if np.isfinite(pre) else None
        reports[ch].dc_db = gains.dc_level(p)
        if reports[ch].nonlinear_hz:
            dev.log.info("find_gain: channel %s shows distortion at %s Hz even at %g dB", ch,
                         ", ".join(f"{f:+.0f}" for f in reports[ch].nonlinear_hz[:5]), g)
    return {ch: splits[ch][1] if ch in splits else chosen[ch] for ch in channels}, \
        {ch: split for ch, (split, _, _) in splits.items()}

def best_split(dev, channels, chosen, look, count, max_clip, clip_level, reports):
    """Of the ways each channel's stages can make its gain (`gains.splits_near`), the one with the least noise for the
    gain (the floor less the gain: the noise referred to the antenna), among those that don't clip or add gain. The
    radio's own split stays unless it is noisier than that by more than `settings.gain.SPLIT_TOL_DB`; then, of the
    splits within the tolerance of the quietest, the one with the least gain ahead of the last stage (the most linear).
    Gain in the stages nearer the antenna lowers the noise figure until the antenna's own noise dominates (a busy
    band): there it buys nothing, and the radio's split stays. Fills in reports' `split_db`. {channel: (split, total dB, psd)} for the
    channels whose split is to change"""
    own = {ch: dev.get_rx_gains_db(channel=ch) for ch in channels}
    candidates = {ch: [own[ch]] + [c for c in gains.splits_near(dev.rx_gain_stages(ch), chosen[ch], settings.gain.SPLITS)
                                    if c != own[ch]] for ch in channels}
    if all(len(c) < 2 for c in candidates.values()):
        return {}
    tried = {ch: [] for ch in channels}   # (noise referred to the antenna [dB], split, total, psd)
    for k in range(max(len(c) for c in candidates.values())):
        for ch in channels:   # (each channel's k-th, or its own again: a read is of every channel at once)
            split = candidates[ch][k] if k < len(candidates[ch]) else own[ch]
            for stage, db in split.items():
                dev.set_rx_gain_db(db, stage, channel=ch, flush=True)
        x = np.atleast_2d(look(count))
        over = gains.clip_fraction(x, clip_level)
        p, floor = gains.quiet_psd(x), gains.quiet_floor(x)
        for i, ch in enumerate(channels):
            total = float(sum(candidates[ch][k].values())) if k < len(candidates[ch]) else None
            # (one that adds gain would look quieter for it where noise after the gain dominates: not one to compare)
            if total is not None and (k == 0 or (over[i] <= max_clip and total <= tried[ch][0][2] + 1e-9)):
                tried[ch].append((float(floor[i]) - total, candidates[ch][k], total, p[i]))
    found = {}
    for ch in channels:
        mine, quietest = tried[ch][0][0], min(t[0] for t in tried[ch])
        if mine <= quietest + settings.gain.SPLIT_TOL_DB:
            reports[ch].split_db = 0.0
            continue
        front = lambda split: sum(list(split.values())[:-1])
        noise_db, split, total, p = min((t for t in tried[ch] if t[0] <= quietest + settings.gain.SPLIT_TOL_DB),
                                        key=lambda t: (front(t[1]), t[0]))
        reports[ch].split_db = mine - noise_db
        found[ch] = (split, total, p)
    return found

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
