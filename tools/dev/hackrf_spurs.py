"""Where the HackRF's receive spurs come from: move one setting at a time and see which of them each spur follows

    python tools/dev/hackrf_spurs.py                      # nothing (or a 50 ohm load) on the port
    python tools/dev/hackrf_spurs.py --freq 16e6 100e6    # only around these

Around each frequency every peak is classed as
    fixed RF        stays at its frequency when the LO moves: it gets in ahead of the mixer, tuning can't remove it
    fixed baseband  stays at its offset from the centre: it moves with the LO, so offset tuning can't dodge it
    moves           neither (a mixing product or an alias): some LO or sample rate puts it elsewhere
and by which gain stage its level follows. The centre spike (the LO leaking through) is reported by itself.
With an antenna connected, whatever is on the air counts as "fixed RF". Receive only.
"""
import argparse
import collections
import pathlib

import numpy as np

from rfcheck import add_device_args, open_device

FREQS = (16e6, 50e6, 100e6, 480e6, 2680e6, 5160e6)   # strong spurs of an empty-port sweep
BIN = 2e3                      # [Hz]
BELOW = 2.5e6                  # the frequency looked at sits this far above the centre
LO_MOVES = (1.3e6, -2.7e6)     # not whole MHz, so they don't land on a spur grid
RATES = (8e6, 10e6, 20e6)      # the second is the reference
IF_GAINS, BB_GAINS = (24, (16, 32)), (20, (10, 30))   # (reference, others) [dB]
CENTRE = 100e3                 # +-Hz that belong to the centre spike
USABLE = 0.4                   # of the sample rate each side: the band's edges roll off
BLOCK = 65536                  # samples per read with dc_correction
TOLERANCE = 10e3               # [Hz] two peaks this close are the same one

def spectrum(sdr, seconds, block=None):
    """(offsets [Hz], mean power [dB], floor [dB]) of what is received now, in bins of BIN. block: read this many samples
    at a time (None: all at once)"""
    Fs = sdr.get_rx_sample_rate()
    nfft = int(round(Fs / BIN))
    n = max(8, int(seconds * Fs) // nfft)
    window = np.hanning(nfft).astype(np.float32)
    total = n * nfft
    size = block or total
    x = np.concatenate([sdr.read(min(size, total - at), timeout=5) for at in range(0, total, size)])
    frames = x.reshape(n, nfft) * window
    p = np.mean(np.abs(np.fft.fft(frames, axis=1))**2, axis=0) / np.sum(window)**2   # a full-scale tone reads 0 dB
    p = 10 * np.log10(np.fft.fftshift(p) + 1e-20)
    floor = np.median(np.lib.stride_tricks.sliding_window_view(np.pad(p, 50, mode="edge"), 101), axis=1)
    return np.fft.fftshift(np.fft.fftfreq(nfft, 1 / Fs)), p, floor

def capture(sdr, args, lo, rate=RATES[1], if_gain=IF_GAINS[0], bb_gain=BB_GAINS[0]):
    if sdr.get_rx_sample_rate() != rate:
        sdr.set_rx_sample_rate(rate, flush=True)
    sdr.set_rx_gain_db(if_gain, stage="IF", flush=True)
    sdr.set_rx_gain_db(bb_gain, stage="BB", flush=True)
    lo = sdr.set_rx_freq(lo, flush=True)
    offsets, p, floor = spectrum(sdr, args.seconds)
    return {"lo": lo, "rate": rate, "offsets": offsets, "p": p, "floor": floor}

def peaks(run, threshold):
    """Baseband offsets of the peaks `threshold` dB over the floor, the centre's and the edges' left out"""
    x, p = run["offsets"], run["p"]
    above = np.nonzero((p - run["floor"] > threshold) & (np.abs(x) > CENTRE) & (np.abs(x) < USABLE * run["rate"]))[0]
    return [float(x[i]) for i in above if p[i] == p[max(i - 5, 0):i + 6].max()]

def visible(run, offset):
    return CENTRE + TOLERANCE < abs(offset) < USABLE * run["rate"] - TOLERANCE

def level_at(run, offset):
    near = np.abs(run["offsets"] - offset) <= TOLERANCE
    return float(run["p"][near].max()), float((run["p"] - run["floor"])[near].max())

def stays(runs, offset_in, threshold):
    """Whether a peak is at offset_in(run) in every run that can show it (None: no run can)"""
    seen = [level_at(r, offset_in(r))[1] > threshold for r in runs if visible(r, offset_in(r))]
    return all(seen) if seen else None

def classify(ref, moved, rated, gained, threshold):
    """[dict] of the reference capture's peaks. moved: other LOs; rated: other sample rates;
    gained: {stage: [(gain step [dB], capture)]}"""
    found = []
    for offset in peaks(ref, threshold):
        rf = ref["lo"] + offset
        level, excess = level_at(ref, offset)
        at_rf = stays(moved, lambda r: rf - r["lo"], threshold)
        at_bb = stays(moved, lambda r: offset, threshold)
        kind = ("unknown" if at_rf is None else "fixed RF" if at_rf else
                "fixed baseband" if at_bb else "moves")
        slopes = {stage: float(np.mean([(level_at(r, offset)[0] - level) / step for step, r in runs]))
                  for stage, runs in gained.items()}   # dB of spur per dB of gain
        follows = "+".join(stage for stage, slope in slopes.items() if slope > 0.5) or "neither"
        found.append({"rf": rf, "offset": offset, "excess": excess, "kind": kind, "follows": follows,
                      "all_rates": stays(rated, lambda r: rf - r["lo"], threshold), "slopes": slopes})
    return found

def look(sdr, args, freq):
    lo = freq - BELOW
    ref = capture(sdr, args, lo)
    moved = [capture(sdr, args, lo + move) for move in LO_MOVES]
    rated = [capture(sdr, args, lo, rate=Fs) for Fs in (RATES[0], RATES[2])]
    gained = {"IF": [(g - IF_GAINS[0], capture(sdr, args, lo, if_gain=g)) for g in IF_GAINS[1]],
              "BB": [(g - BB_GAINS[0], capture(sdr, args, lo, bb_gain=g)) for g in BB_GAINS[1]]}
    return classify(ref, moved, rated, gained, args.threshold), ref

def centre_spike(sdr, args, freq):
    """The LO leaking through: level over the floor and width at several gains, drift, and what dc_correction leaves"""
    print(f"\ncentre spike at {freq / 1e6:g} MHz")
    print(f"  {'IF':>3} {'BB':>3} {'level dBFS':>11} {'over floor':>11} {'width kHz':>10}")
    for if_gain, bb_gain in [(IF_GAINS[0], BB_GAINS[0])] + [(g, BB_GAINS[0]) for g in IF_GAINS[1]] + \
                            [(IF_GAINS[0], g) for g in BB_GAINS[1]]:
        run = capture(sdr, args, freq, if_gain=if_gain, bb_gain=bb_gain)
        near = np.abs(run["offsets"]) <= CENTRE
        floor = float(np.median(run["floor"][near]))
        width = np.count_nonzero(run["p"][near] > floor + args.threshold) * BIN
        top = float(run["p"][near].max())
        print(f"  {if_gain:>3} {bb_gain:>3} {top:>11.1f} {top - floor:>11.1f} {width / 1e3:>10.0f}")

    capture(sdr, args, freq)
    Fs = sdr.get_rx_sample_rate()
    means = np.array([sdr.read(int(0.1 * Fs), timeout=5).mean() for _ in range(30)])
    print(f"  mean of 100 ms blocks over 3 s: |DC| {abs(means.mean()):.2e}, "
          f"spread {np.std(means) / (abs(means.mean()) + 1e-20):.1%} of it")
    sdr.dc_correction = True
    try:
        # in blocks much shorter than its 100 ms, as an application reads: a longer read has its own mean subtracted
        for _ in range(int(Fs) // BLOCK):   # 1 s, for its running mean to settle
            sdr.read(BLOCK, timeout=5)
        offsets, p, floor = spectrum(sdr, args.seconds, block=BLOCK)
        near = np.abs(offsets) <= CENTRE
        print(f"  with dc_correction: {p[near].max() - np.median(floor[near]):.1f} dB over the floor")
    finally:
        sdr.dc_correction = False

def main():
    parser = add_device_args(argparse.ArgumentParser(description=__doc__,
                                                     formatter_class=argparse.RawDescriptionHelpFormatter))
    parser.add_argument("--freq", type=float, nargs="+", default=FREQS, help="[Hz] to look around")
    parser.add_argument("--threshold", type=float, default=10.0, help="dB over the floor that makes a peak")
    parser.add_argument("--seconds", type=float, default=0.2, help="averaged for each capture")
    parser.add_argument("--out", type=pathlib.Path, default=pathlib.Path("antenna_runs/spurs.npz"))
    args = parser.parse_args()
    args.driver = args.driver or "hackrf"

    saved, counts = {}, collections.Counter()
    with open_device(args) as sdr:
        sdr.initialize(rate=RATES[1], freq=args.freq[0] - BELOW)
        sdr.set_rx_gain_db(0, stage="RF")
        sdr.start_rx()
        print(f"{'MHz':>10} {'offset':>8} {'dB':>5}  {'class':<15} {'all rates':<9} {'follows':<8} dB/dB IF, BB")
        for freq in args.freq:
            found, ref = look(sdr, args, freq)
            key = f"{freq / 1e6:g}"
            saved.update({f"{key}_{name}": ref[name] for name in ("lo", "offsets", "p", "floor")})
            if not found:
                print(f"{freq / 1e6:>10.3f}  no peaks")
            for s in found:
                counts[s["kind"], s["follows"]] += 1
                rates = {True: "yes", False: "no", None: "-"}[s["all_rates"]]
                print(f"{s['rf'] / 1e6:>10.3f} {s['offset'] / 1e6:>+8.3f} {s['excess']:>5.0f}  {s['kind']:<15} "
                      f"{rates:<9} {s['follows']:<8} {s['slopes']['IF']:+.2f}, {s['slopes']['BB']:+.2f}")
        print("\npeaks by class and the gain they follow:")
        for (kind, follows), n in sorted(counts.items()):
            print(f"  {n:>4}  {kind}, follows {follows}")
        for freq in dict.fromkeys((args.freq[0], args.freq[-1])):
            centre_spike(sdr, args, freq)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(args.out, **saved)
    print(f"\nsaved the reference spectra to {args.out}")

if __name__ == "__main__":
    main()
