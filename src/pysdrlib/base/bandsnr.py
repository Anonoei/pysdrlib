"""`find_gain(signal=, empty=)`: the gain with the best SNR of a named band over a named empty one, a program that knows where its
signal is and where there is none (a channel and the guard band beside it) needs no model of the radio's noise to ask for it"""
import numpy as np

from .. import err
from . import gain as gains
from . import settings


def _bins(freqs, band, label):
    lo, hi = float(band[0]), float(band[1])
    if not lo < hi:
        raise err.InvalidValue(f"find_gain: {label} is (low, high) in Hz, low below high, not {tuple(band)!r}")
    return (freqs >= lo) & (freqs <= hi)


def band_db(p_db, mask):
    """The mean power (dB per bin) of the bins `mask` selects in a psd (dB): the mean of powers, not of dB"""
    return float(10 * np.log10(np.mean(10 ** (np.asarray(p_db)[..., mask] / 10)) + 1e-30))


def spur_bins(spectra_db, mask, line_db):
    """Bins of `mask` that stand `line_db` over the band's median in some of `spectra_db` ({gain: psd}) and not in all: lines that
    come with gain (distortion, a radio's own spur at one setting), not a signal that is always there: {gain: [excess dB per bin]}"""
    lines = {}
    for g, p in spectra_db.items():
        band = np.asarray(p)[mask]
        lines[g] = band - np.median(band) >= line_db
    every = np.logical_and.reduce(list(lines.values()))
    out = {}
    for g, p in spectra_db.items():
        band = np.asarray(p)[mask]
        only = lines[g] & ~every
        out[g] = [float(x) for x in (band - np.median(band))[only]]
    return out


def band_snr_gains(dev, channels, steps, ceiling, set_gains, look, count, signal, empty, reports):
    """For each channel, of the gains up to its `ceiling` (dB: the most that doesn't clip, less the headroom; `settings.gain.LADDER` of
    them, evenly from the least), the one whose `signal` band stands highest over its `empty` one (Hz, over the air), less the
    strongest line that shows in `empty` at that gain and not at all of them (`spur_bins`). DC and the LO leakage around it
    (`gain.dc_width` bins either side) count in neither band. Where gains score alike (within 0.5 dB) the least wins.
    Returns {channel: dB}; `reports[ch]` has `floor_db` (the `empty` band at each gain), `band_snr_db` (`signal` over `empty`) and
    `spur_db` (the line taken off), each by gain"""
    chosen = {}
    rungs = max(2, int(settings.gain.LADDER))
    usable = {ch: [g for g in steps[ch] if g <= ceiling[ch]] or [min(steps[ch])] for ch in channels}
    ladders = {}
    for ch in channels:
        u = usable[ch]
        ladders[ch] = sorted({u[round(k * (len(u) - 1) / (rungs - 1))] for k in range(rungs)})
    spectra = {ch: {} for ch in channels}
    for k in range(max(len(v) for v in ladders.values())):
        want = {ch: ladders[ch][min(k, len(ladders[ch]) - 1)] for ch in channels}
        got = set_gains(want)
        x = np.atleast_2d(look(count))
        p = np.atleast_2d(gains.psd(x))
        for i, ch in enumerate(channels):
            spectra[ch][got[ch]] = p[i]
    for ch in channels:
        rate = dev.get_rx_sample_rate(ch)
        nfft = len(next(iter(spectra[ch].values())))
        freqs = dev.get_rx_freq(ch) + np.linspace(-rate / 2, rate / 2, nfft, endpoint=False)
        away = gains.outside_dc(spectra[ch][next(iter(spectra[ch]))], gains.dc_width(nfft))   # (DC and the LO's leakage are no signal and no floor)
        sig, emp = _bins(freqs, signal, "signal") & away, _bins(freqs, empty, "empty") & away
        if not sig.any() or not emp.any():
            raise err.InvalidValue(f"find_gain: signal {tuple(signal)!r} and empty {tuple(empty)!r} must each reach bins of the "
                                   f"{(freqs[0] / 1e6):.3f} to {(freqs[-1] / 1e6):.3f} MHz the radio receives, away from DC")
        if (sig & emp).any():
            raise err.InvalidValue("find_gain: signal and empty overlap")
        spurs = spur_bins(spectra[ch], emp, settings.gain.LINE_DB)
        scores, snr, penalties = {}, {}, {}
        for g, p in spectra[ch].items():
            penalties[g] = max(spurs[g], default=0.0)
            snr[g] = band_db(p, sig) - band_db(p, emp)
            scores[g] = snr[g] - penalties[g]
        best = max(scores.values())
        chosen[ch] = min(g for g, s in scores.items() if s >= best - 0.5)
        reports[ch].floor_db = {g: band_db(p, emp) for g, p in spectra[ch].items()}
        reports[ch].band_snr_db, reports[ch].spur_db = snr, penalties
        reports[ch].snr_loss_db = best - scores[chosen[ch]]
    return chosen
