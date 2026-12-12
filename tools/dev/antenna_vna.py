"""Measure antenna SWR and impedance with a LiteVNA (or NanoVNA V2) over USB, port 1

    python tools/dev/antenna_vna.py cal open     # each standard in turn, where the antenna will go
    python tools/dev/antenna_vna.py cal short
    python tools/dev/antenna_vna.py cal load
    python tools/dev/antenna_vna.py check        # load back on: how well it repeats (not how accurate it is)
    python tools/dev/antenna_vna.py measure SK577-88cm
    python tools/dev/antenna_vna.py plot SK577-88cm ANT500             # a panel each, rated good to bad
    python tools/dev/antenna_vna.py plot --stop 3800 SK577-88cm ANT500  # leaving out what you don't trust

The USB protocol gives raw readings, so the calibration is done here (the one stored in the VNA is not used). It
assumes ideal open, short and load, which gets less accurate towards the top of the range. Calibrate again after
changing an adapter or cable. The VNA drives a weak signal into whatever is on the port.
"""
import argparse
import os
import pathlib
import select
import struct
import termios
import time
import tty

import numpy as np

# (start, stop, step) in Hz: fine where antennas are sharp. One calibration covers them all
SEGMENTS = ((20e6, 100e6, 0.25e6), (100e6, 1000e6, 1e6), (1000e6, 6000e6, 5e6))
STANDARDS = ("open", "short", "load")
Z0 = 50.0
RATINGS = ((1, 2, "#d8ecd2", "good"), (2, 3, "#eef3cf", "fair"), (3, 5, "#fbe9c6", "poor"), (5, 10, "#f6dcd6", "bad"))
TICKS = (20, 30, 50, 70, 100, 150, 200, 300, 400, 500, 700, 1000, 1500, 2000, 2500, 3000, 3800, 5000, 6000)
VALUE = struct.Struct("<6iH6x")  # forward, reflected, through (re, im), frequency index

class VNA:
    def __init__(self, port):
        self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY)
        tty.setraw(self.fd)
        termios.tcflush(self.fd, termios.TCIOFLUSH)
        os.write(self.fd, bytes(8))  # no-ops: finish any half-sent command
        os.write(self.fd, b"\x0d")
        if self._read(1) != b"2":
            raise SystemExit(f"{port} does not answer the NanoVNA V2 protocol")

    def close(self):
        os.write(self.fd, bytes([0x20, 0x26, 2]))  # back to the VNA's own screen
        os.close(self.fd)

    def _read(self, count):
        data = b""
        while len(data) < count:
            if not select.select([self.fd], [], [], 3)[0]:
                raise SystemExit("the VNA stopped answering: unplug it and try again")
            data += os.read(self.fd, count - len(data))
        return data

    def sweep(self, start, step, points, average):
        """Raw S11 at start, start + step..., the mean of `average` readings"""
        os.write(self.fd, struct.pack("<BBQ", 0x23, 0x00, int(start)))
        os.write(self.fd, struct.pack("<BBQ", 0x23, 0x10, int(step)))
        os.write(self.fd, struct.pack("<BBH", 0x21, 0x20, points))
        os.write(self.fd, struct.pack("<BBH", 0x21, 0x22, 1))
        total = np.zeros(points, complex)
        for n in range(average + 1):  # the first sweep may hold readings from before the settings changed
            os.write(self.fd, bytes([0x20, 0x30, 0]))  # empty the FIFO
            seen = np.zeros(points, bool)
            done = 0
            while done < points:
                count = min(255, points - done)
                os.write(self.fd, bytes([0x18, 0x30, count]))
                for fr, fi, rr, ri, _, _, i in VALUE.iter_unpack(self._read(count * VALUE.size)):
                    if i < points and not seen[i]:
                        seen[i] = True
                        if n:
                            total[i] += complex(rr, ri) / complex(fr, fi)
                done += count
            if not seen.all():
                raise SystemExit(f"{np.sum(~seen)} points of a sweep did not arrive")
        return total / average

def grid():
    freqs = [np.arange(a, b, s) for a, b, s in SEGMENTS]
    return np.concatenate(freqs + [[SEGMENTS[-1][1]]])

def raw_sweep(args):
    vna = VNA(args.port)
    try:
        parts = []
        for i, (a, b, s) in enumerate(SEGMENTS):
            points = round((b - a) / s) + (i == len(SEGMENTS) - 1)
            parts.append(vna.sweep(a, s, points, args.average))
        return np.concatenate(parts)
    finally:
        vna.close()

def correct(args, raw):
    """One-port short/open/load correction"""
    try:
        cal = {name: np.load(args.out / f"cal-{name}.npy") for name in STANDARDS}
    except FileNotFoundError as e:
        raise SystemExit(f"not calibrated: {e.filename} is missing (run `cal`)") from None
    e00 = cal["load"]
    a, b = cal["open"] - e00, cal["short"] - e00
    e11 = (a + b) / (a - b)
    tracking = a * (1 - e11)
    return (raw - e00) / (tracking + e11 * (raw - e00))

def swr(gamma):
    mag = np.minimum(np.abs(gamma), 0.999)
    return (1 + mag) / (1 - mag)

def bands(freqs, ok):
    edges = np.flatnonzero(np.diff(np.concatenate(([False], ok, [False])).astype(int)))
    return ", ".join(f"{freqs[a] / 1e6:.0f}-{freqs[b - 1] / 1e6:.0f}" for a, b in edges.reshape(-1, 2)) or "none"

def cal(args):
    args.out.mkdir(parents=True, exist_ok=True)
    raw = raw_sweep(args)
    np.save(args.out / f"cal-{args.standard}.npy", raw)
    print(f"saved {args.standard}: raw {20 * np.log10(np.median(np.abs(raw))):.1f} dB median")

def check(args):
    freqs = grid()
    loss = -20 * np.log10(np.abs(correct(args, raw_sweep(args))) + 1e-9)
    for a, b in ((20e6, 1e9), (1e9, 3e9), (3e9, 6e9)):
        part = loss[(freqs >= a) & (freqs <= b)]
        print(f"{a / 1e6:5.0f}-{b / 1e6:<5.0f} MHz: return loss {np.median(part):.0f} dB, worst {part.min():.0f} dB")

def measure(args):
    freqs = grid()
    gamma = correct(args, raw_sweep(args))
    path = args.out / f"{args.label}.s1p"
    rows = "".join(f"{f:.0f} {g.real:.6f} {g.imag:.6f}\n" for f, g in zip(freqs, gamma))
    path.write_text(f"! {args.label}, {time.strftime('%Y-%m-%d %H:%M')}\n# HZ S RI R 50\n{rows}")
    s = swr(gamma)
    z = Z0 * (1 + gamma) / (1 - gamma)
    best = np.argmin(s)
    print(f"saved {path}")
    print(f"best: SWR {s[best]:.2f} at {freqs[best] / 1e6:.2f} MHz, {z[best].real:.0f}{z[best].imag:+.0f}j ohm")
    for limit in (2, 3):
        print(f"SWR under {limit} (MHz): {bands(freqs, s < limit)}")
    bad = np.abs(gamma) > 1.05
    if bad.any():  # more back than was sent: the calibration does not hold there
        print(f"unreliable: impossible readings from {freqs[bad].min() / 1e6:.0f} to {freqs[bad].max() / 1e6:.0f} MHz")

def plot(args):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(len(args.labels), 1, figsize=(16, 0.6 + 3 * len(args.labels)), layout="constrained",
                             squeeze=False)
    ticks = [t for t in TICKS if t <= args.stop]
    for ax, label in zip(axes[:, 0], args.labels):
        f, re, im = np.loadtxt(args.out / f"{label}.s1p", comments=("!", "#"), unpack=True)
        gamma = re + 1j * im
        f = f / 1e6
        for low, high, color, rating in RATINGS:
            ax.axhspan(low, high, color=color, linewidth=0)
            ax.text(1.005, np.sqrt(low * high), rating, transform=ax.get_yaxis_transform(), va="center")
        for low, *_ in RATINGS[1:]:
            ax.axhline(low, color="#6f6e69", linewidth=0.9, linestyle="--")
        for tick in ticks:
            ax.axvline(tick, color="#b5b4ae", linewidth=0.8)
        ax.plot(f, swr(gamma), color="#1c5cab", linewidth=1.5)
        bad = f[(np.abs(gamma) > 1.05) & (f <= args.stop)]
        if bad.size:
            ax.axvspan(bad.min(), bad.max(), facecolor="none", edgecolor="#8a8984", hatch="//", linewidth=0)
        ax.set(xscale="log", yscale="log", xlim=(20, args.stop), ylim=(1, 10), ylabel="SWR")
        ax.set_xticks(ticks, [str(t) if t < 1000 else f"{t / 1000:g}G" for t in ticks])
        ax.set_yticks((1, 1.5, 2, 3, 5, 10), ("1", "1.5", "2", "3", "5", "10"))
        ax.minorticks_off()
        ax.tick_params(length=0)
        ax.set_title(label, loc="left", fontweight="bold")
        for spine in ax.spines.values():
            spine.set_visible(False)
    fig.suptitle("Antenna SWR: lower is better, above 10 is off the top, hatched is unreliable. MHz (G = GHz)",
                 x=0.01, ha="left")
    path = args.out / f"{'-'.join(args.labels)}.png"
    fig.savefig(path, dpi=110)
    print(f"saved {path}")

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", default="/dev/ttyACM0")
    parser.add_argument("--out", type=pathlib.Path, default=pathlib.Path("antenna_runs/vna"))
    parser.add_argument("--average", type=int, default=2, help="sweeps averaged (default 2)")
    commands = parser.add_subparsers(required=True)
    p = commands.add_parser("cal")
    p.add_argument("standard", choices=STANDARDS)
    p.set_defaults(run=cal)
    commands.add_parser("check").set_defaults(run=check)
    p = commands.add_parser("measure")
    p.add_argument("label")
    p.set_defaults(run=measure)
    p = commands.add_parser("plot")
    p.add_argument("labels", nargs="+")
    p.add_argument("--stop", type=float, default=6000, help="highest frequency shown, MHz (default 6000)")
    p.set_defaults(run=plot)
    args = parser.parse_args()
    args.run(args)

if __name__ == "__main__":
    main()
