"""The algorithms over a device's public calls: `Device.sweep` and `Device.find_gain` (documented there)"""
import dataclasses
import math

import numpy as np

from .. import err
from .. import units
from . import gain as gains
from . import settings
from . import track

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
    near = None   # (auto: the last step's gain, where the next step's search starts)
    to_set = None if auto else gain   # (set once tuned: a range may follow the frequency)
    try:
        while True:
            for f in freqs:
                # at the end of the radio's range the offset goes the other way, or not at all: `f` itself is what's asked
                for off in dict.fromkeys((offset, -offset, 0.0)):
                    try:
                        tuned = dev.set_rx_freq(float(f) + off, channel=channel, flush=True) - off
                        break
                    except err.InvalidValue:
                        if not off:
                            raise
                if to_set is not None:
                    dev.set_rx_gain(to_set, channel=channel, flush=True)
                    to_set = None
                if auto:
                    dev.find_gain(channel=channel, timeout=timeout, skip=skip, goal=AUTO[gain], near=near)
                    near = dev.get_rx_gain_db(channel=channel)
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
                yield (tuned, x, m) if meta else (tuned, x)
            if not repeat:
                break
    finally:
        if started and dev.state["rx"]:
            dev.stop_rx()

# What `set_rx_gain` (and `sweep(gain=)`, `initialize(rx_gain=)`, `record --gain`) take for `find_gain`: its goal
AUTO = {"auto": "snr", "auto-clip": "clip"}
GOALS = ("clip", "snr")

def measure_tx_rx_latency(dev, burst_seconds, repeat, timeout):
    """`Device.measure_tx_rx_latency`: a known burst transmitted at a time of the radio's clock and found in what it receives, `repeat`
    times; the time from one to the other, with how far the runs differ"""
    caps = dev.caps
    if not (caps.timed_tx and caps.timed_start and caps.full_duplex):
        raise err.NotSupported(f"{type(dev).NAME} can't transmit and receive at once on one clock (caps.timed_tx, timed_start, full_duplex)")
    if dev.state["rx"] or dev.state["tx"]:
        raise err.Busy("stop receiving and transmitting first: the measurement runs its own streams")
    rx, tx = dev.rx_channels[0], dev.tx_channels[0]
    rate = dev.get_rx_sample_rate(rx)
    if abs(dev.get_tx_sample_rate(tx) - rate) > 1e-6 * rate:
        dev.set_tx_sample_rate(rate, tx)
    n = max(256, int(round(float(burst_seconds) * rate)))
    rng = np.random.default_rng(1)
    amplitude = settings.latency.BURST_AMPLITUDE
    burst = (amplitude * (rng.choice([-1.0, 1.0], n) + 1j * rng.choice([-1.0, 1.0], n))).astype(np.complex64)
    count = int(round((settings.latency.TX_AFTER + settings.latency.TRAIL) * rate)) + n
    size = 1 << int(count + n - 1).bit_length()
    reference = np.conj(np.fft.fft(burst, size))
    found, ratios = [], []
    for _ in range(int(repeat)):
        now = dev.get_time()
        start_rx = now + settings.latency.RX_AHEAD
        start_tx = start_rx + settings.latency.TX_AFTER
        dev.start_rx(at=start_rx)
        try:
            dev.start_tx(at=start_tx)
            try:
                dev.write(burst, timeout=timeout)
                dev.stop_tx(drain=True)
            except BaseException:
                if dev.state["tx"]:
                    dev.stop_tx()
                raise
            x, meta = dev.read(count, timeout=timeout, meta=True)
        finally:
            dev.stop_rx()
        if meta.hw_time is None:
            raise err.NotSupported(f"{type(dev).NAME} gives no time of its clock with its samples (RxMeta.hw_time)")
        if meta.gaps:
            raise err.Dropped(f"{sum(g[1] for g in meta.gaps):,} samples were lost during the measurement: run it again")
        magnitude = np.abs(np.fft.ifft(np.fft.fft(x, size) * reference))[:count]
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
        found.append(meta.hw_time + (k + shift) / rate - start_tx)
        ratios.append(ratio)
    seconds = float(np.median(found))
    caps.tx_rx_latency, caps.tx_rx_latency_measured = seconds, True
    return {"seconds": seconds, "samples": seconds * rate, "rate": float(rate), "spread": float(max(found) - min(found)),
            "runs": [float(f) for f in found], "peak_db": 20 * math.log10(min(ratios)), "freq": dev.get_rx_freq(rx)}


def _count_input_from_here(dev, channels, target, timeout):
    """Start counting a DDC's input at full scale (`take_rx_overload`) past what the last change's flush skips: what
    arrives until then is still at the setting before. (Nothing to do without a DDC)"""
    if dev.take_rx_overload(channels) is None:
        return
    # (past the first the flush lets through. A block, not one sample: a read skips its own size at a time)
    dev.read(4096, timeout=timeout, channel=target)
    dev.take_rx_overload(channels)


def find_gain(dev, channel, count, max_clip, clip_level, headroom_db, confirm, timeout, skip, capture, goal="clip",
              report=False, knee_margin_db=6.0, near=None):
    """`Device.find_gain`"""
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
    joint = multi and dev.caps.shared.get("gain", "channel") != "channel"
    target = channels if multi else channel
    confirm = 4 * int(count) if confirm is None else int(confirm)
    steps = {ch: gains.settings_of(dev.rx_gain_stages(ch)) for ch in channels}
    measured = {ch: {} for ch in channels}   # gain in effect [dB] -> share of samples clipping
    # goal="snr": each read's quiet spectrum and floor, for its ladder ({channel: {gain in effect [dB]: ...}})
    spectra, floors = {ch: {} for ch in channels}, {ch: {} for ch in channels}

    def set_gains(want):
        """Set each channel's gain (dB): {channel: the gain in effect}"""
        got = {}
        for ch, g in want.items():
            dev.set_rx_gain(units.dB(g), channel=ch, flush=True)
            got[ch] = dev.get_rx_gain_db(channel=ch)
        return got

    dev.set_rx_overload_level(clip_level)
    seen = {}   # the input's share at full scale, for the last look (what a DDC hides: see Device.take_rx_overload)
    bursts = dict.fromkeys(channels, 0.0)   # how far each channel's loudest stood over its quiet, in any look

    def look(n):
        """`n` samples of every channel, (channels, n), after `skip`"""
        if skip:
            dev.read(int(skip), timeout=timeout, channel=target)
        _count_input_from_here(dev, channels, target, timeout)
        x = np.atleast_2d(dev.read(int(n), timeout=timeout, channel=target))
        seen["input"] = dev.take_rx_overload(channels)
        if headroom_db is None:
            for ch, row in zip(channels, x):
                bursts[ch] = max(bursts[ch], gains.burst_db(row))
        return x

    def over_of(x):
        """Each channel's share of `x` clipping: or its input's, where a DDC hid it"""
        over = gains.clip_share(x, clip_level)
        return over if seen.get("input") is None else np.maximum(over, seen["input"])
    look.over_of = over_of

    def clipping(want, n, cache=True):
        """Set each channel's gain (dB), and the share of `n` samples clipping, by channel. With cache, a gain a
        channel already got is not read again (several settings asked for can come out the same)"""
        got = set_gains(want)
        if cache and all(got[ch] in measured[ch] for ch in channels):
            return {ch: measured[ch][got[ch]] for ch in channels}
        x = look(n)
        over = over_of(x).tolist()
        share = dict(zip(channels, [max(over)] * len(over) if joint else over))
        if cache:
            for ch in channels:
                measured[ch][got[ch]] = share[ch]
            if goal == "snr":   # (a step of the ladder, if it falls near one)
                p, floor = np.atleast_2d(gains.quiet_psd(x)), np.atleast_1d(gains.quiet_floor(x))
                for i, ch in enumerate(channels):
                    spectra[ch][got[ch]], floors[ch][got[ch]] = p[i], float(floor[i])
        return share

    def start_at(ch):
        """The index of the setting the search starts at: the highest not over `near`, or the most gain"""
        want = near.get(ch, near.get(str(ch))) if isinstance(near, dict) else near   # (over JSON: "0")
        if want is None:
            return len(steps[ch]) - 1
        return max(0, int(np.searchsorted(steps[ch], float(want) + 1e-9)) - 1)

    started = not dev.state["rx"]
    if started:
        dev.start_rx(channels=None if channels == (0,) and 0 in dev.rx_channels else channels)
    try:
        with gains.quiet_rounding():
            # each channel's bracket: lo, the index of the highest setting known not to clip (-1: none), and hi, of the
            # lowest known to clip (len: none); None while not known. From `near`, it gallops out (1, 2, 4... settings)
            # until it is known, then halves
            top = {ch: len(steps[ch]) - 1 for ch in channels}
            first = {ch: start_at(ch) for ch in channels}
            share = clipping({ch: steps[ch][first[ch]] for ch in channels}, count)
            lo, hi, stride = {}, {}, dict.fromkeys(channels, 1)
            for ch in channels:
                if share[ch] <= max_clip:
                    lo[ch], hi[ch] = first[ch], len(steps[ch]) if first[ch] == top[ch] else None
                else:
                    hi[ch], lo[ch] = first[ch], -1 if first[ch] == 0 or near is None else None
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
                share = clipping({ch: steps[ch][probe[ch] if ch in probe else max(lo[ch], 0)] for ch in channels}, count)
                for ch, i in probe.items():
                    galloping = hi[ch] is None or lo[ch] is None
                    if share[ch] <= max_clip:
                        lo[ch] = i
                        if hi[ch] is None and i == top[ch]:
                            hi[ch] = len(steps[ch])
                    else:
                        hi[ch] = i
                        if lo[ch] is None and i == 0:
                            lo[ch] = -1
                    if galloping:
                        stride[ch] *= 2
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
                back = headroom_db
                if back is None:   # (room over a signal that comes and goes: a later burst may be stronger than any seen)
                    back = settings.gain.BURST_HEADROOM_DB if bursts[ch] > settings.gain.BURST_DB else 0.0
                if back:
                    gain = max([g for g in steps[ch] if g <= gain - back] or [steps[ch][0]])
                chosen[ch] = gain
            reports = {ch: gains.GainReport(0.0, 0.0, clip_db[ch]) for ch in channels}
            splits = {}
            if goal == "snr":
                chosen, splits = snr_gains(dev, channels, steps, chosen, reports, set_gains, look, count, joint,
                                           knee_margin_db, max_clip, clip_level, spectra, floors)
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

def _torn(floor):
    """Whether noise floors ({gain dB: floor}) can't be of one signal: lower at a higher gain, or risen by much more than it
    (looks shorter than the bursts, some in one and some between them)"""
    return any(not -settings.gain.TORN_DB <= floor[b] - floor[a] <= (b - a) + settings.gain.TORN_RISE_DB
               for a in floor for b in floor if b > a)

def snr_gains(dev, channels, steps, ceiling, reports, set_gains, look, count, joint, knee_margin_db, max_clip,
              clip_level, spectra, floors):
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
    rates = {ch: dev.get_rx_sample_rate(ch) or dev.caps.default_rate or 0.0 for ch in channels}
    ladder_db = {ch: set() for ch in channels}   # the gains of the ladder (in effect)

    def measure(want, cache=True):
        """Each channel's psd at the gains wanted ({channel: dB}): {channel: (gain in effect, psd)}. Without cache, a
        fresh read's `quiet_psd` (what is there all the time), not kept"""
        if cache and all(want[ch] in spectra[ch] for ch in channels):   # (read already, at a gain it can set)
            return {ch: (want[ch], spectra[ch][want[ch]]) for ch in channels}
        got = set_gains(want)
        if not cache or not all(got[ch] in spectra[ch] for ch in channels):
            x = look(count)
            p = np.atleast_2d(gains.quiet_psd(x))   # (what is there all the time: not a burst)
            if not cache:
                return {ch: (got[ch], p[i]) for i, ch in enumerate(channels)}
            floor = np.atleast_1d(gains.quiet_floor(x))
            for i, ch in enumerate(channels):
                spectra[ch][got[ch]], floors[ch][got[ch]] = p[i], float(floor[i])
        return {ch: (got[ch], spectra[ch][got[ch]]) for ch in channels}

    # the noise floor along a ladder of gains, from the least to the ceiling (a gain read already, if one is near)
    usable = {ch: [g for g in steps[ch] if g <= ceiling[ch]] for ch in channels}
    ladder = max(2, int(settings.gain.LADDER))

    def climb():
        for k in range(ladder):
            want = {}
            for ch in channels:
                g = usable[ch][round(k * (len(usable[ch]) - 1) / (ladder - 1))]
                near = (usable[ch][-1] - usable[ch][0]) / (ladder - 1) / 3
                seen = [s for s in spectra[ch] if abs(s - g) <= near and s <= ceiling[ch] and s not in ladder_db[ch]]
                want[ch] = min(seen, key=lambda s: abs(s - g)) if k not in (0, ladder - 1) and seen else g
            for ch, (got, _) in measure(want).items():
                ladder_db[ch].add(got)

    climb()
    if any(_torn({g: floors[ch][g] for g in ladder_db[ch]}) for ch in channels):
        longer = min(int(max(rates.values()) * settings.gain.BURST_SECONDS), settings.gain.BURST_MOST)
        if longer > count:
            count = longer   # (`measure`, and all that follows)
            for ch in channels:
                spectra[ch].clear(), floors[ch].clear(), ladder_db[ch].clear()
            climb()
    chosen, models, spurs, knee_at, lowest, floor_squeeze = {}, {}, {}, {}, {}, {}
    for ch in channels:
        floor = {g: floors[ch][g] for g in sorted(ladder_db[ch])}
        # a floor that stops rising at the top is compression, not noise (noise from the front end rises 1 dB/dB there):
        # a band one signal fills, whose floor is the signal. Those steps leave the fit, and cap the gain
        fit = list(floor)
        rise = [(floor[b] - floor[a]) / (b - a) for a, b in zip(fit, fit[1:])]   # (dB/dB of each step)
        last = max((k for k, r in enumerate(rise) if r >= 0.8), default=None)   # the last step rising as noise does
        if last is not None and last + 1 < len(rise) and all(r < 0.5 for r in rise[last + 1:]):
            fit = fit[:last + 2]
        knee_db, post, pre, slope = gains.noise_knee(fit, [floor[g] for g in fit], knee_margin_db)
        reports[ch].knee_db, reports[ch].floor_db = knee_db, floor
        models[ch] = (post, pre, slope)
        # a knee below the least gain measured (the front end's noise, or a signal filling the band, over the noise after
        # the gain at every gain) shows nothing about the least gains: there a radio's first stages are turned down and
        # its noise figure worsens, which a floor that is a signal doesn't show (an RTL-SDR on an LTE carrier lost 2 dB
        # of SNR at 0 dB). So two steps above the least
        least = fit[0] + 2 * settings.gain.STEP_DB if knee_db < fit[0] else knee_db
        chosen[ch] = next((g for g in usable[ch] if g >= least), usable[ch][-1])
        if len(fit) < len(floor):
            above = list(floor)[len(fit)]   # (the first step dropped: how much less than the gain its floor grew)
            floor_squeeze[ch] = (above - fit[-1]) - (floor[above] - floor[fit[-1]])
            chosen[ch] = min(chosen[ch], fit[-1])
        knee_at[ch] = chosen[ch]
        # the radio's own spurs: over the floor at the least gain, and no higher a good step above it
        g0 = min(floor)
        g1 = next((g for g in floor if g >= g0 + 2 * settings.gain.STEP_DB), max(floor))
        spurs[ch] = set(gains.fixed_bins(spectra[ch][g0], spectra[ch][g1], g1 - g0, floor[g0],
                                         most=settings.gain.SPUR_RISE).tolist()) if g1 > g0 else set()
        nfft, p0 = len(spectra[ch][g0]), spectra[ch][g0]
        runs = np.split(np.asarray(sorted(spurs[ch]), int), np.flatnonzero(np.diff(sorted(spurs[ch])) > 1) + 1)
        peaks = [int(run[np.argmax(p0[run])]) for run in runs if len(run)]   # (one for each: the window spreads it)
        reports[ch].spurs_hz = ((np.asarray(peaks) - nfft // 2) * rates[ch] / nfft).tolist()
    for ch in channels:   # the SNR of the strongest signals itself, where there are any
        ladder = sorted(ladder_db[ch])
        top, under = ladder[-1], ladder[-2]
        strong = np.setdiff1d(gains.signal_bins(spectra[ch][top], floors[ch][top]), list(spurs[ch]))
        # (linear ones: a distortion product grows faster than the gain, and its "SNR" with it)
        rise = spectra[ch][top][strong] - spectra[ch][under][strong]
        strong = strong[rise <= 1.2 * (top - under) + 1.0]
        if len(strong) >= 3:
            snr = {g: float(np.median(spectra[ch][g][strong])) - floors[ch][g] for g in ladder}
            reports[ch].signal_db = snr
            plateau = gains.plateau(list(snr), list(snr.values()), settings.gain.PLATEAU_DB, models[ch][2])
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
                    lowest[ch] = min(g_lo - settings.gain.STEP_DB, chosen[ch] - settings.gain.MAX_BACKOFF_DB)
                    break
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
        """For each of the `active` channels, from two pairs of reads at `lower` and `chosen`: (gain in effect, the bins
        that grew faster than the gain, nfft, how much less than the gain the strong signals grew (None: there are
        none), whether that is compression (over `settings.gain.COMPRESS_DB` and the two pairs' difference))"""
        pairs = [(measure(lower, cache=False), measure(chosen, cache=False)) for _ in range(2)]
        out = {}
        for ch in active:
            (g_lo, lo1), (g_hi, hi1) = pairs[0][0][ch], pairs[0][1][ch]
            lo2, hi2 = pairs[1][0][ch][1], pairs[1][1][ch][1]
            step = g_hi - g_lo
            scatter = np.maximum(np.abs(hi1 - hi2), np.abs(lo1 - lo2))   # what each bin does by itself
            grew = set(np.asarray(gains.nonlinear_bins((lo1 + lo2) / 2, (hi1 + hi2) / 2, step, scatter_db=scatter)
                                  if step > 0 else []).tolist())
            hi = (hi1 + hi2) / 2
            strong = np.setdiff1d(gains.signal_bins(hi, gains.noise_floor(hi)), list(grew | spurs[ch]))
            each = [gains.compression(lo, hi, step, strong) for lo, hi in ((lo1, hi1), (lo2, hi2))] if step > 0 else []
            less = None if not each or None in each else float(np.mean(each))
            squeezed = less is not None and less > settings.gain.COMPRESS_DB + abs(each[0] - each[1])
            out[ch] = (g_hi, grew, len(hi1), less, squeezed)
        return out

    # distortion and compression: what grows faster than the gain, and strong signals growing slower, from a step below
    # to the gain chosen, in two pairs of reads; down to `MAX_BACKOFF_DB` below the knee's gain (or the strong signals'
    # plateau, if lower), or the bottom of the ladder's step where they compress
    for ch in channels:
        lowest.setdefault(ch, min(chosen[ch], knee_at[ch]) - settings.gain.MAX_BACKOFF_DB)
    done, tested = set(), {}
    while True:
        below = {ch: step_below(ch, chosen[ch]) for ch in channels}
        active = [ch for ch in channels if ch not in done and below[ch] is not None]
        if not active:
            break
        lower = {ch: below[ch] if ch in active else chosen[ch] for ch in channels}
        seen = nonlinear(lower, active)
        if any(seen[ch][1] or seen[ch][4] for ch in active):   # again: they are there every time, a moment's change isn't
            again = nonlinear(lower, active)
            seen = {ch: (g, bins & again[ch][1], n, less, squeezed and again[ch][4])
                    for ch, (g, bins, n, less, squeezed) in seen.items()}
        down = []
        for ch in active:
            g_hi, grew, nfft, less, squeezed = seen[ch]
            reports[ch].nonlinear_hz = offsets_hz(ch, sorted(grew), nfft)
            reports[ch].compression_db = less
            tested[ch] = g_hi
            if (grew or squeezed) and below[ch] >= lowest[ch]:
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
    if not joint:
        set_gains(chosen)   # (a cached `measure` leaves the radio where it last was: `best_split` starts from its split)
    splits = {} if joint else best_split(dev, channels, look, count, max_clip, clip_level, reports)
    for ch in channels:
        post, pre, slope = models[ch]
        g, p = final[ch]
        if ch in splits:
            g, p = splits[ch][1], splits[ch][2]
        if tested.get(ch) != g:   # (distortion seen at another gain is not this one's)
            reports[ch].nonlinear_hz, reports[ch].compression_db = [], None
        if reports[ch].compression_db is None:   # (none measured on signals: the floor's own, where it compressed)
            reports[ch].compression_db = floor_squeeze.get(ch)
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
    return {ch: splits[ch][1] if ch in splits else chosen[ch] for ch in channels}, \
        {ch: split for ch, (split, _, _) in splits.items()}

def best_split(dev, channels, look, count, max_clip, clip_level, reports):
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
        over = getattr(look, "over_of", lambda x: gains.clip_share(x, clip_level))(x)   # (the input's too, with a DDC)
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
