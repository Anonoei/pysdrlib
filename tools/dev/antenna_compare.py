"""Compare antennas by what they receive off the air, one at a time on the same radio

    python tools/dev/antenna_compare.py measure none          # nothing on the port: the radio's own noise and spurs
    python tools/dev/antenna_compare.py measure SK577         # then each antenna, same place, same position
    python tools/dev/antenna_compare.py measure M6-DVBT
    python tools/dev/antenna_compare.py compare SK577 M6-DVBT # the first is the reference

It is a relative measurement: it says where an antenna hears more or less than the reference, and only where
something is on the air. It is no SWR or gain measurement. Receive only.
"""
import argparse
import pathlib

import numpy as np

from rfcheck import add_device_args, open_device

RATE = 20e6
NFFT = 1024             # 19.5 kHz bins
KEEP = 8e6              # +-Hz of each step kept (the band edges roll off)
DC = 200e3              # +-Hz around the centre dropped (the LO leaking through)
CHUNK = NFFT * 64       # averaged together; the max over chunks catches bursts

def measure(args):
    freqs = np.arange(args.start + KEEP, args.stop + KEEP, 2 * KEEP)
    offsets = np.fft.fftshift(np.fft.fftfreq(NFFT, 1 / RATE))
    keep = (offsets >= -KEEP) & (offsets < KEEP) & (np.abs(offsets) > DC)
    window = np.hanning(NFFT).astype(np.float32)
    norm = np.sum(window**2) * NFFT
    out_f, out_mean, out_max, clipped = [], [], [], []
    with open_device(args) as sdr:
        sdr.initialize(rate=RATE, freq=freqs[0])
        for stage, gain in (("RF", 0), ("IF", args.if_gain), ("BB", args.bb_gain)):
            sdr.set_rx_gain_db(gain, stage=stage)
        for freq, x in sdr.sweep(freqs, count=CHUNK * args.chunks, timeout=5):
            frames = x.reshape(args.chunks, -1, NFFT) * window
            p = np.mean(np.abs(np.fft.fftshift(np.fft.fft(frames, axis=2), axes=2))**2, axis=1) / norm
            out_f.append(freq + offsets[keep])
            out_mean.append(10 * np.log10(p.mean(axis=0)[keep] + 1e-20))
            out_max.append(10 * np.log10(p.max(axis=0)[keep] + 1e-20))
            clipped.append(np.mean((np.abs(x.real) > 0.98) | (np.abs(x.imag) > 0.98)))
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / f"{args.label}.npz"
    np.savez_compressed(path, freq=np.concatenate(out_f), mean=np.concatenate(out_mean), max=np.concatenate(out_max),
                        gains=(args.if_gain, args.bb_gain), chunks=args.chunks)
    bad = [f"{f / 1e6:.0f}" for f, c in zip(freqs, clipped) if c > 1e-3]
    print(f"saved {path} ({len(freqs)} steps)")
    if bad:
        print(f"clipping around (MHz): {', '.join(bad)} -- lower --if-gain/--bb-gain and measure every antenna again")

def load(args, label):
    return np.load(args.out / f"{label}.npz")

def compare(args):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    base = load(args, "none")
    labels = args.labels
    runs = [load(args, label) for label in labels]
    for label, run in zip(labels, runs):
        if not (np.array_equal(run["freq"], base["freq"]) and np.array_equal(run["gains"], base["gains"])):
            raise SystemExit(f"{label} was measured with other settings than 'none': measure it again")
    freq = base["freq"]
    # dB each antenna adds over the empty port; max-hold so bursty signals (Wi-Fi, cellular) count
    excess = [run["max"] - base["max"] for run in runs]
    on_air = np.logical_or.reduce([e > args.threshold for e in excess])
    edges = np.arange(freq.min() // args.band * args.band, freq.max() + args.band, args.band)

    print(f"dB relative to {labels[0]}, median over bins where something is on air ('-': nothing heard)")
    print(f"{'MHz':>12} {'bins':>6} " + " ".join(f"{label:>14}" for label in labels))
    centres, rel = [], [[] for _ in labels]
    for lo, hi in zip(edges[:-1], edges[1:]):
        sel = on_air & (freq >= lo) & (freq < hi)
        enough = sel.sum() >= 5
        values = [np.median(run["max"][sel] - runs[0]["max"][sel]) if enough else np.nan for run in runs]
        centres.append((lo + hi) / 2e6)
        for r, v in zip(rel, values):
            r.append(v)
        cells = " ".join(f"{v:>+14.1f}" if enough else f"{'-':>14}" for v in values)
        print(f"{lo / 1e6:>5.0f}-{hi / 1e6:<6.0f} {sel.sum():>6} {cells}")

    fig, (top, bottom) = plt.subplots(2, 1, figsize=(16, 9), sharex=True)
    for label, e in zip(labels, excess):
        top.plot(freq / 1e6, e, linewidth=0.5, label=label)
    top.set_ylabel("dB over empty port (max hold)")
    for label, r in zip(labels, rel):
        bottom.plot(centres, r, marker=".", label=label)
    bottom.set_ylabel(f"dB relative to {labels[0]}")
    bottom.set_xlabel("MHz")
    for ax in (top, bottom):
        ax.legend()
        ax.grid(alpha=0.3)
    fig.tight_layout()
    path = args.out / "compare.png"
    fig.savefig(path, dpi=120)
    print(f"plot: {path}")

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=pathlib.Path, default=pathlib.Path("antenna_runs"), help="where runs are kept")
    commands = parser.add_subparsers(dest="command", required=True)
    m = add_device_args(commands.add_parser("measure", help="sweep and save one antenna"))
    m.add_argument("label", help="its name; 'none' for the empty port")
    m.add_argument("--start", type=float, default=1e6, help="[Hz]")
    m.add_argument("--stop", type=float, default=6e9, help="[Hz]")
    m.add_argument("--if-gain", type=int, default=24, help="[dB, steps of 8]")
    m.add_argument("--bb-gain", type=int, default=20, help="[dB, steps of 2]")
    m.add_argument("--chunks", type=int, default=8, help="%(default)s x 3.3 ms per step")
    m.set_defaults(run=measure)
    c = commands.add_parser("compare", help="table and plot of saved runs against the first")
    c.add_argument("labels", nargs="+")
    c.add_argument("--band", type=float, default=100e6, help="width of each table row [Hz]")
    c.add_argument("--threshold", type=float, default=6.0, help="dB over the empty port that counts as on air")
    c.set_defaults(run=compare)
    args = parser.parse_args()
    args.run(args)

if __name__ == "__main__":
    main()
