"""Gain arithmetic, pure: what a device's stages can make, how a total is shared between them (`Device.set_rx_gain`),
whether samples clip (`clip_fraction`, `Device.find_gain`), and what the noise floor says about the gain worth having
(`psd`, `noise_floor`, `noise_knee`, `nonlinear_bins`: `Device.find_gain(goal="snr")`)"""
import contextlib
import contextvars
import dataclasses
import functools
import itertools
import math
import weakref

import numpy as np

from . import settings

# The stage setters `Device` made from CAPS (a driver's own method of the same name is left alone)
GENERATED_SETTERS: "weakref.WeakSet" = weakref.WeakSet()

# Whether rounding a gain to a stage's step passes without a warning. It reaches `Device._clamp_gain` through drivers'
# gain hooks, so it is not an argument; a context variable keeps it to the thread that is making the gain call
# The clipping rule `find_gain` goes by, for a program that judges samples the same way (`clip_fraction`)
CLIP_LEVEL = 0.98   # I or Q at this share of full scale or beyond counts as clipping
MAX_CLIP = 1e-4     # the share of samples that may clip at a gain that "doesn't clip"

_QUIET = contextvars.ContextVar("pysdrlib_quiet_gain_rounding", default=False)

@contextlib.contextmanager
def quiet_rounding():
    """For the length of a gain call whose steps are not the caller's choice (a fraction, a search)"""
    token = _QUIET.set(True)
    try:
        yield
    finally:
        _QUIET.reset(token)

def rounding_is_quiet():
    return _QUIET.get()

def clip_fraction(samples, level: float = CLIP_LEVEL):
    """The share of `samples` (full scale +-1, as a device gives them) with I or Q at `level` of full scale or beyond:
    what `Device.find_gain`'s `max_clip` is a limit on (it also takes 8 clipped samples within 64 for a burst clipping).
    A float for 1-D samples; for (channels, n), an array with each channel's.
    0 for no samples.

    (What `record` and `FileSink` count as `clipped` is another thing: samples the file's format could not hold.)"""
    x = np.asarray(samples)
    over = (np.abs(x.real) >= level) | (np.abs(x.imag) >= level)
    share = over.mean(axis=-1) if x.shape[-1] else np.zeros(x.shape[:-1])
    return float(share) if x.ndim == 1 else share

def clip_share(samples, level: float = CLIP_LEVEL):
    """`clip_fraction`, as `find_gain` and gain tracking judge it: where `settings.gain.CLUSTER` samples of any
    `settings.gain.CLUSTER_SPAN` clip, a burst did, and the share is at least that, however long the samples (a share of all of them would let a short burst
    in a long look pass). A float for 1-D samples; for (channels, n), an array"""
    x = np.asarray(samples)
    if x.ndim > 1:
        return np.array([clip_share(row, level) for row in x])
    over = (np.abs(x.real) >= level) | (np.abs(x.imag) >= level)
    at = np.flatnonzero(over)
    share = len(at) / len(x) if len(x) else 0.0
    least, span = settings.gain.CLUSTER, settings.gain.CLUSTER_SPAN
    if len(at) >= least and (at[least - 1:] - at[:len(at) - least + 1]).min() < span:
        share = max(share, least / span)
    return float(share)

# --- the spectrum: the noise floor, its knee, and what grows faster than the gain (find_gain(goal="snr")) --- #
def psd(samples, nfft: int | None = None):
    """The averaged power spectrum of `samples` (full scale +-1), in dB per bin with DC in the middle (`fftshift`'s
    order): a full-scale tone reads 0 dB in its bin. Hann-windowed blocks of `nfft` (None: `settings.gain.NFFT`; fewer
    when there are fewer samples). (nfft,) for 1-D samples, (channels, nfft) for (channels, n)"""
    x = np.asarray(samples)
    nfft = int(min(settings.gain.NFFT if nfft is None else nfft, x.shape[-1]))
    if nfft < 1:
        raise ValueError("psd: no samples")
    n = x.shape[-1] // nfft
    window = np.hanning(nfft).astype(np.float32) if nfft > 1 else np.ones(1, np.float32)
    frames = x[..., :n * nfft].reshape(*x.shape[:-1], n, nfft) * window
    power = np.mean(np.abs(np.fft.fft(frames, axis=-1)) ** 2, axis=-2) / float(np.sum(window)) ** 2
    return 10 * np.log10(np.fft.fftshift(power, axes=-1) + 1e-30)

def dc_width(nfft: int) -> int:
    """Bins either side of DC that the floor and spur measures leave out: DC offset and LO leakage, and the window's
    spread of them"""
    return max(3, math.ceil(0.005 * nfft))

def outside_dc(p_db, dc):
    nfft = p_db.shape[-1]
    keep = np.ones(nfft, bool)
    keep[max(0, nfft // 2 - dc):nfft // 2 + dc + 1] = False
    return keep

def noise_floor(p_db, dc: int | None = None):
    """The noise floor of a `psd` (dB per bin): its median bin, leaving out DC (`dc_width` bins either side) and the
    strongest tenth of the bins (signals). A signal over more than about half the band reads as the floor"""
    p = np.asarray(p_db)
    keep = outside_dc(p, dc_width(p.shape[-1]) if dc is None else dc)
    floor = np.percentile(p[..., keep], 45, axis=-1)   # the median of the weakest nine tenths
    return float(floor) if p.ndim == 1 else floor

_HOPS = 4   # blocks overlap: one starts every quarter of `settings.gain.BLOCK`

def _block_power(x):
    """The power of the blocks of 1-D `x`: `settings.gain.BLOCK` samples, one starting every quarter of that"""
    hop = settings.gain.BLOCK // _HOPS
    n = x.shape[-1] // hop
    pieces = x[:n * hop].reshape(n, hop)
    power = np.mean(pieces.real ** 2 + pieces.imag ** 2, axis=1, dtype=np.float64)
    sums = np.concatenate(([0.0], np.cumsum(power)))
    return np.maximum((sums[_HOPS:] - sums[:-_HOPS]) / _HOPS, 0.0)

def _quiet_level(power):
    """The power of the quiet: the `settings.gain.QUIET_BLOCKS`th quietest block's (so a few odd ones don't set it)"""
    least = min(settings.gain.QUIET_BLOCKS, len(power))
    return np.partition(power, least - 1)[least - 1]

def quiet_frames(x, nfft: int | None = None):
    """The quiet stretches of 1-D samples, end to end: what is in a block (`settings.gain.BLOCK` samples, overlapping)
    within `settings.gain.QUIET_DB` of the power of the quiet (`_quiet_level`). A steady signal keeps all of them;
    bursts leave the gaps between them, which must be a block and a quarter long to be sure. Stretches of a frame
    (`nfft`) or more are taken alone where there are enough of them, so a spectrum's frames are not pieced together.
    All of `x` when it is under twice `settings.gain.QUIET_FRAMES` frames"""
    x = np.asarray(x)
    nfft = int(settings.gain.NFFT if nfft is None else nfft)
    least = settings.gain.QUIET_FRAMES * nfft
    if x.shape[-1] < 2 * least:
        return x
    hop = settings.gain.BLOCK // _HOPS
    power = _block_power(x)
    blocks = power <= _quiet_level(power) * 10 ** (settings.gain.QUIET_DB / 10)
    quiet = np.zeros(len(blocks) + _HOPS - 1, bool)   # each quarter: in any quiet block
    for k in range(_HOPS):
        quiet[k:k + len(blocks)] |= blocks
    if quiet.all():
        return x
    edges = np.flatnonzero(np.diff(np.concatenate(([False], quiet, [False])).astype(np.int8))) * hop
    runs = [x[a:a + (b - a) // nfft * nfft] for a, b in zip(edges[::2], edges[1::2]) if b - a >= nfft]
    if sum(map(len, runs)) >= least:
        return np.concatenate(runs)
    return x[:len(quiet) * hop].reshape(len(quiet), hop)[quiet].reshape(-1)

def burst_db(samples, nfft: int | None = None):
    """How far the loudest block of 1-D `samples` stands over their quiet ones (dB): near 0 for a steady signal, the
    height of the bursts for one that comes and goes. 0 when they are too few to say"""
    x = np.asarray(samples)
    nfft = int(settings.gain.NFFT if nfft is None else nfft)
    if x.shape[-1] < 2 * settings.gain.QUIET_FRAMES * nfft:
        return 0.0
    power = _block_power(x)
    return float(10 * np.log10((power.max() + 1e-30) / (_quiet_level(power) + 1e-30)))

def _quiet_pieces(x, parts, nfft):
    """The `quiet_frames` of 1-D samples in up to `parts` pieces, none of them a few frames only (a spectrum of those
    reads low)"""
    q = quiet_frames(x, nfft)
    if len(q) < len(x):
        frame = int(settings.gain.NFFT if nfft is None else nfft)
        parts = max(1, min(parts, len(q) // (settings.gain.QUIET_FRAMES * frame)))
    n = len(q) // parts
    return [q] if n < 64 else [q[k * n:(k + 1) * n] for k in range(parts)]

def quiet_floor(samples, parts: int = 8, nfft: int | None = None):
    """The `noise_floor` of `samples` (full scale +-1; (channels, n): each channel's) in their quiet stretches
    (`quiet_frames`), the least over `parts` pieces of those: noise is there all the time, while a burst (or anything
    else that comes and goes) raises the floor of the frames it is in"""
    x = np.asarray(samples)
    if x.ndim > 1:
        return np.array([quiet_floor(row, parts, nfft) for row in x])
    return float(min(noise_floor(psd(p, nfft)) for p in _quiet_pieces(x, parts, nfft)))

def quiet_psd(samples, parts: int = 8, nfft: int | None = None):
    """The `psd` of what is there all the time: each bin's least over `parts` pieces of the quiet stretches of `samples`
    (`quiet_frames`). A burst (and distortion it makes) is not in it, and a modulated signal's bins move less than in
    one psd"""
    x = np.asarray(samples)
    if x.ndim > 1:
        return np.array([quiet_psd(row, parts, nfft) for row in x])
    return np.min([psd(p, nfft) for p in _quiet_pieces(x, parts, nfft)], axis=0)

def dc_level(p_db, dc: int | None = None):
    """How far the strongest bin within `dc_width` of DC stands over the `noise_floor` (dB): DC offset and LO leakage.
    Over ~10 dB, turn on `Device.dc_correction` (or the radio's own, as UHD's `dc_offset_auto`), or tune off the signal
    (`sweep(offset=)`): gain doesn't remove it"""
    p = np.asarray(p_db)
    dc = dc_width(p.shape[-1]) if dc is None else dc
    near = p[..., ~outside_dc(p, dc)].max(axis=-1)
    level = near - noise_floor(p, dc)
    return float(level) if p.ndim == 1 else level

def noise_knee(gains_db, floors_db, margin_db: float = 6.0):
    """Where more gain stops buying SNR, from the noise floor measured at several gains (dB, dB per bin).

    The floor is noise added after the gain (ADC, baseband: flat as the gain changes, or rising slowly where a radio's
    gain table moves stages around: `slope` dB per dB, 0 to `settings.gain.MAX_SLOPE`) and noise from before it (the antenna's and the front
    end's: up 1 dB for each dB): floor(g) = 10 log10(10^((post + slope g)/10) + 10^((g + pre)/10)). Below the knee the
    first dominates and each dB of gain is (1 - slope) dB of SNR; above it the second does and SNR holds, while
    distortion keeps growing. The knee is the gain where the front-end noise is `margin_db` over the post-gain noise
    (6 dB: SNR within 1 dB of its best).

    Returns (knee_db, post_db, pre_db, slope). knee_db is inf when the front end's noise isn't seen (the noise after
    the gain hides it at every gain measured: more gain is all SNR) and -inf when it dominates throughout (even the
    least gain is enough); pre_db or post_db is then -inf"""
    g = np.asarray(gains_db, float)
    p = 10 ** (np.asarray(floors_db, float) / 10)
    ok = p > 1e-25   # (a read of zeros: nothing measured)
    g, p = g[ok], p[ok]
    if len(g) < 2 or np.ptp(g) <= 0:
        return math.inf, -math.inf, -math.inf, 0.0
    G = 10 ** (g / 10)
    # least squares on the relative error (each floor counts the same however low): (a S_i + b G_i) / p_i ~ 1, for
    # each slope of the post-gain noise; the slope whose fit is closest (in dB)
    best = None
    for slope in np.arange(0.0, settings.gain.MAX_SLOPE + 0.01, 0.05):
        S = 10 ** (slope * g / 10)
        (a, b), *_ = np.linalg.lstsq(np.stack([S / p, G / p], axis=1), np.ones_like(p), rcond=None)
        if a > 0 and b > 0:
            err = float(np.sum(np.log10(p / (a * S + b * G)) ** 2))
            if best is None or err < best[0] - 1e-12:
                best = (err, float(slope), float(a), float(b))
    if best is not None:
        _, slope, a, b = best
    else:   # one of the two isn't seen: fit the other alone (flat)
        slope, u = 0.0, G / p
        if np.sum(u) > 0 and np.ptp(10 * np.log10(p)) >= 0.9 * np.ptp(g):
            a, b = 0.0, float(np.sum(u) / np.sum(u * u))
        else:
            a, b = float(1 / np.mean(1 / p)), 0.0
    S = 10 ** (slope * g / 10)
    fitted = a * S + b * G
    scatter = float(np.std(10 * np.log10(p / fitted)))
    # the front end's noise is seen when it adds more than the measurements' own scatter at the most gain
    seen = 10 * np.log10(fitted[-1] / (a * S[-1])) if a > 0 else math.inf
    if b <= 0 or seen < max(1.0, 3 * scatter):
        return math.inf, 10 * math.log10(a), -math.inf, slope
    pre = 10 * math.log10(b)
    if a <= 0:
        return -math.inf, -math.inf, pre, slope
    post = 10 * math.log10(a)
    return (post - pre + margin_db) / (1 - slope), post, pre, slope

def snr_loss(gain_db, post_db, pre_db, slope: float = 0.0):
    """dB of SNR lost at `gain_db` to noise added after the gain (the `noise_knee` model): 0 where it doesn't count"""
    if not math.isfinite(pre_db):
        return math.inf if math.isfinite(post_db) else 0.0
    if not math.isfinite(post_db):
        return 0.0
    return 10 * math.log10(1 + 10 ** ((post_db + slope * gain_db - pre_db - gain_db) / 10))

def signal_bins(p_db, floor_db, above_db: float = 15.0, most: int | None = None, dc: int | None = None):
    """The strongest bins of a `psd` that stand `above_db` over its floor, leaving DC out: at most `most` (None: a
    fiftieth of the bins, and at least 3), strongest first. How far they stand over the floor as the gain changes is
    the SNR itself (a signal's SNR grows with gain while the noise after the gain counts, and holds once the noise
    from before it does): `find_gain(goal="snr")` checks the knee against it, as a band full of signals (FM
    broadcast) raises the floor the knee is fitted to"""
    p = np.asarray(p_db)
    keep = outside_dc(p, dc_width(p.shape[-1]) if dc is None else dc)
    idx = np.flatnonzero(keep & (p > floor_db + above_db))
    most = max(3, p.shape[-1] // 50) if most is None else most
    return idx[np.argsort(p[idx])[::-1][:most]]

def plateau(gains_db, snr_db, within_db: float, slope: float = 0.0):
    """The least gain at which `snr_db` (measured at `gains_db`, ascending) comes within `within_db` of its best.

    One read's SNR moves a dB or two, so the curve is fitted, not read off point by point: SNR(g) = best - 10 log10(1 +
    10^((c - (1 - slope) g)/10)), the `noise_knee` model seen from a signal (it grows (1 - slope) dB for each dB while
    noise after the gain counts, and holds once noise from before it does), with `slope` the post-gain noise's (from
    `noise_knee`), over the gains up to the best SNR (past it, compression and clipping: another curve). Where it
    doesn't fit (scatter over 1.5 dB: fewer than 3 gains, or a curve of another shape),
    interpolated between the gains measured instead. No higher than the most gain measured (the SNR still grows
    there: more gain is all SNR, up to the ceiling)"""
    g, v = np.asarray(gains_db, float), np.asarray(snr_db, float)
    peak = int(np.argmax(v))
    g, v = g[:peak + 1], v[:peak + 1]
    if len(g) >= 3 and slope < 1:
        k = 1.0 - slope
        best = None
        for c in np.arange(k * g[0] - 30, k * g[-1] + 30, 0.25):
            loss = 10 * np.log10(1 + 10 ** ((c - k * g) / 10))
            top = float(np.mean(v + loss))
            err = float(np.sqrt(np.mean((v - top + loss) ** 2)))
            if best is None or err < best[0]:
                best = (err, c)
        err, c = best
        if err <= 1.5:
            at = (c - 10 * math.log10(10 ** (within_db / 10) - 1)) / k
            return float(min(max(at, g[0]), g[-1]))
    target = v.max() - within_db
    k = int(np.argmax(v >= target))
    if k == 0:
        return float(g[0])
    return float(g[k - 1] + (g[k] - g[k - 1]) * (target - v[k - 1]) / (v[k] - v[k - 1]))

def fixed_bins(p_low, p_high, step_db, floor_db=None, above_db: float = 10.0, most: float = 0.3, dc: int | None = None):
    """The bins of two `psd`s, at a gain and `step_db` above it, that stand `above_db` over the floor at the lower gain
    (`floor_db`: its `noise_floor`) and hardly moved (less than `most` of the step): spurs of the radio's own, made
    after its gain (clocks, the ADC), which more gain lowers against the signal. A signal from the antenna grows with
    the gain. DC is left out. Their indexes (DC at nfft // 2)"""
    lo, hi = np.asarray(p_low), np.asarray(p_high)
    floor = noise_floor(lo, dc) if floor_db is None else floor_db
    keep = outside_dc(lo, dc_width(lo.shape[-1]) if dc is None else dc)
    return np.flatnonzero(keep & (lo > floor + above_db) & (np.abs(hi - lo) < most * step_db))

def compression(p_low, p_high, step_db, bins):
    """How much less than the gain step (dB) the `bins` (strong signals: `signal_bins`, less distortion and the radio's
    own spurs) grew from `p_low` to `p_high`, by their median: the front end compressing, which `clip_fraction` can't
    see (it is the same for every signal: the gain itself falls). None for fewer than 3 bins"""
    bins = np.asarray(bins, int)
    if len(bins) < 3:
        return None
    return float(step_db - np.median(np.asarray(p_high)[bins] - np.asarray(p_low)[bins]))

def splits_near(stages, total, most: int = 8, at_most: bool = False):
    """Ways a direction's stages ({name: GainStage}, in signal order) can make `total` dB, for comparing their noise:
    each setting of the stages before the last (nearer the antenna), with the last (nearest the ADC) making up the rest,
    kept when the sum is within 1 dB (or half the last stage's step) of `total`. At most `most`, spread from the least
    gain ahead of the last stage to the most. at_most: none that makes more than `total`. A list of {name: gain}, the
    least front gain first; [] for one stage"""
    names = list(stages)
    if len(names) < 2:
        return []
    last = stage_values(stages[names[-1]])
    tol = max(1.0, resolution(stages[names[-1]]) / 2) + 1e-9
    found = {}
    for front in itertools.product(*(stage_values(stages[n]) for n in names[:-1])):
        fits = [v for v in last if not at_most or sum(front) + v <= total + 1e-9]
        rest = min(fits, key=lambda v: abs(sum(front) + v - total), default=None)
        if rest is not None and abs(sum(front) + rest - total) <= tol:
            found[front] = dict(zip(names, (*front, rest)))
    order = sorted(found, key=lambda f: (sum(f), tuple(-v for v in f)))
    if len(order) > most:
        order = [order[round(k * (len(order) - 1) / (most - 1))] for k in range(most)]
    return [found[f] for f in order]

def nonlinear_bins(p_low, p_high, step_db, floor_db=None, above_db: float = 15.0, slope: float = 1.8,
                   dc: int | None = None, scatter_db=0.0):
    """The bins of two `psd`s, at a gain and `step_db` above it, that grew faster than the gain: distortion (a third-order
    product grows 3 dB for each dB, a second-order one 2). Anything linear grows at most 1 dB/dB (noise after the gain
    grows less), and spurs of the radio's own (clocks) not at all. A bin counts when it stands `above_db` over the floor
    at the higher gain (`floor_db`: its `noise_floor`) and grew more than `slope` times the step, and `scatter_db` more
    (each bin's, or one for all: how much it moves between reads at one gain; a modulated signal's bins move several
    dB). DC is left out.
    Returns their indexes (in the psd's order, DC at nfft // 2)"""
    lo, hi = np.asarray(p_low), np.asarray(p_high)
    floor = noise_floor(hi, dc) if floor_db is None else floor_db
    keep = outside_dc(hi, dc_width(hi.shape[-1]) if dc is None else dc)
    grew = (hi - lo > slope * step_db + np.asarray(scatter_db)) & (hi > floor + above_db) & keep
    return np.flatnonzero(grew)

@dataclasses.dataclass
class GainReport:
    """What `Device.find_gain(report=True)` measured on a channel, and the gain it set.

    gain, gain_db: the gain set (a fraction of the range, dB). clip_db: the highest that doesn't clip.
    The rest only for goal="snr": knee_db: where SNR stops growing (`noise_knee`: inf, more gain is all SNR; -inf, none
    is); floor_db: the noise floor (dB per bin) at each gain measured ({gain dB: floor}); snr_loss_db: the SNR given up
    at the gain set, against the most there is (`snr_loss`; None when more gain would be all SNR: the ceiling is set);
    nonlinear_hz: offsets (Hz) of the distortion seen at the gain set; dc_db: DC and LO leakage over the floor at the
    gain set (`dc_level`); signal_db: the strongest signals over the floor at each gain measured ({gain dB: dB}; empty
    when there were none: `signal_bins`); stages_db: the gain of each stage set; split_db: dB less noise for the gain
    than the radio's own split of it would have had (0: its own was kept); spurs_hz: offsets (Hz) of the radio's own
    spurs, which don't grow with the gain (`fixed_bins`); compression_db: how much less than the gain step the strong
    signals grew just below the gain set (`compression`; None: no strong signals).
    For `find_gain(signal=, empty=)`: floor_db is the `empty` band's level at each gain, band_snr_db the `signal` band over it
    ({gain dB: dB}), spur_db the strongest line in `empty` at that gain and not at all of them, the penalty taken off the
    score ({gain dB: dB}); snr_loss_db is what the gain set gives up against the best score"""
    gain: float
    gain_db: float
    clip_db: float
    knee_db: float | None = None
    floor_db: dict = dataclasses.field(default_factory=dict)
    snr_loss_db: float | None = None
    nonlinear_hz: list = dataclasses.field(default_factory=list)
    dc_db: float | None = None
    signal_db: dict = dataclasses.field(default_factory=dict)
    stages_db: dict = dataclasses.field(default_factory=dict)
    split_db: float | None = None
    spurs_hz: list = dataclasses.field(default_factory=list)
    compression_db: float | None = None
    band_snr_db: dict = dataclasses.field(default_factory=dict)
    spur_db: dict = dataclasses.field(default_factory=dict)

    def to_dict(self):
        """For JSON (a server's reply): infinities as strings"""
        def num(v):
            return v if v is None or math.isfinite(v) else str(v)
        out = dataclasses.asdict(self)
        out.update(knee_db=num(self.knee_db), snr_loss_db=num(self.snr_loss_db),
                   floor_db=[[g, f] for g, f in self.floor_db.items()],
                   signal_db=[[g, f] for g, f in self.signal_db.items()],
                   band_snr_db=[[g, f] for g, f in self.band_snr_db.items()],
                   spur_db=[[g, f] for g, f in self.spur_db.items()])
        return out

    @classmethod
    def from_dict(cls, d):
        known = {f.name for f in dataclasses.fields(cls)}
        fields = {k: v for k, v in d.items() if k in known}   # (a newer server's report: what this one knows of it)
        for name in ("knee_db", "snr_loss_db"):
            if isinstance(fields.get(name), str):
                fields[name] = float(fields[name])
        for name in ("floor_db", "signal_db", "band_snr_db", "spur_db"):
            fields[name] = {float(g): float(f) for g, f in fields.get(name) or ()}
        return cls(**fields)

def settings_of(stages):
    """The total gains (dB, ascending) a direction's stages ({name: GainStage}) can make"""
    options = [stage_values(spec) for spec in stages.values()]
    if not options:
        return [0.0]
    if np.prod([len(o) for o in options], dtype=float) > 1e5:   # too many to list: whole dB across the range
        lo, hi = sum(min(o) for o in options), sum(max(o) for o in options)
        return sorted(set(np.arange(lo, hi, 1.0).tolist()) | {hi})
    return sorted({round(sum(combo), 6) for combo in itertools.product(*options)})

# --- the gain split (Device._split_gain), cached: a device's stages are fixed, and a GUI's gain slider asks again and again
@functools.lru_cache(maxsize=1024)
def split(stages, reserve, by_db, total, name):
    """{stage: gain} sharing `total` between `stages` ((name, GainStage) pairs, in signal order); see `_split_gain`"""
    names = [n for n, _ in stages]
    spec = dict(stages)
    options = [stage_values(spec[n]) for n in names]
    if np.prod([len(o) for o in options], dtype=float) > 1e6:
        raise NotImplementedError(f"{name}: too many gain combinations to search; split it in the driver")

    def load(n, v):
        span = spec[n].max - spec[n].min
        return v - spec[n].min if by_db else ((v - spec[n].min) / span if span else 0.0)

    def best_of(combos):
        best, best_key = None, None
        for combo in combos:
            total_db = sum(combo)
            used = [load(n, v) for n, v in zip(names, combo) if n not in reserve]
            key = (round(abs(total_db - total), 9), total_db > total,
                   sum(v - spec[n].min for n, v in zip(names, combo) if n in reserve),
                   (max(used) - min(used)) if used else 0.0,
                   tuple(-v for v in combo))   # a tie: gain nearer the antenna (stages are listed in signal order)
            if best_key is None or key < best_key:
                best, best_key = combo, key
        return best, best_key

    if reserve:   # first without the reserve stages
        held = [o if n not in reserve else (spec[n].min,) for n, o in zip(names, options)]
        combo, key = best_of(itertools.product(*held))
        steps = [resolution(spec[n]) for n in names if n not in reserve]
        if combo is not None and key[0] <= (min(steps) if steps else 0):
            return tuple(zip(names, combo))
    combo, _ = best_of(itertools.product(*options))
    return tuple(zip(names, combo))

def resolution(spec):
    """The finest change a stage can make"""
    values = sorted(set(stage_values(spec)))
    gaps = [b - a for a, b in zip(values, values[1:])]
    return min(gaps) if gaps else 0

def stage_values(spec):
    """The gains a stage can be set to: its table, its steps, or (continuous) whole dB from its least, and its most"""
    if spec.values:
        return tuple(spec.values)
    step = spec.step or 1
    if all(isinstance(v, int) for v in (spec.min, spec.max, step)):
        return tuple(range(spec.min, spec.max + 1, step))
    values = [v for v in np.arange(spec.min, spec.max + step / 2, step).tolist() if v <= spec.max + 1e-9]
    if values and abs(values[-1] - spec.max) <= 1e-9:
        values[-1] = spec.max
    elif not spec.step:
        values.append(spec.max)
    return tuple(values)
