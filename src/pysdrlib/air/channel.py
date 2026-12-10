"""`TxChannel` and `RxChannel`: what a device attaches to an `Air` to transmit into it, and to receive from it"""
import itertools
import os
import time

import numpy as np

from .. import warn
from . import settings
from .oscillator import Oscillator

_IDS = itertools.count()
CLOCKS = ("wall", "samples")


def _vec(v):
    v = np.asarray(v, dtype=np.float64)
    if v.shape != (3,):
        raise ValueError(f"a position or velocity is three numbers (x, y, z metres), not {v.tolist()!r}")
    return v


def _clock(clock):
    if clock not in CLOCKS:
        raise ValueError(f"{clock!r}: a channel's clock is one of {', '.join(CLOCKS)}")
    return clock


class TxChannel:
    """One transmit channel's stream in an air: `write(samples)` places them at their time (see `pysdrlib.air`)"""
    def __init__(self, air, rate, freq, clock="wall", position=(0.0, 0.0, 0.0), velocity=(0.0, 0.0, 0.0), ppm=0.0, phase_noise=None, seed=None):
        from ..shm.stream import ShmStream
        self.air, self.clock = air, _clock(clock)
        self.osc = Oscillator(ppm, phase_noise, None if seed is None else [seed, 1])
        self.nominal = (float(rate), float(freq))   # what was asked for: the air carries what the reference makes of it
        self.rate, self.freq = float(rate) * self.osc.scale, float(freq) * self.osc.scale
        self.position, self.velocity = _vec(position), _vec(velocity)
        self.stream = ShmStream(f"{air.prefix}{os.getpid()}-{next(_IDS)}", self.rate, self.freq, capacity=air.capacity,
                                directory=air.directory, clock=clock, air=air.name,
                                pos=list(self.position), vel=list(self.velocity))
        self.t0 = None if clock == "wall" else 0.0   # the time of index 0 of this generation (wall: at the first write)
        self.index = 0                               # the index of the next sample, in this generation

    def __repr__(self):
        return f"TxChannel({self.air.name!r}, {self.stream.name!r})"

    def write(self, samples, rate=None, freq=None, scale=1.0):
        """Transmit complex64 `samples` (full scale +-1) into the air, scaled by `scale` (linear). A new `rate` or `freq` is a
        new generation, starting after what was written before. On the wall clock this waits, as a radio's queue does,
        so no more than ~0.1 s is ahead of now. Returns the count written"""
        x = np.ascontiguousarray(samples, dtype=np.complex64)
        if scale != 1.0:
            x = x * np.float32(scale)
        rate = self.nominal[0] if rate is None else float(rate)
        freq = self.nominal[1] if freq is None else float(freq)
        if (rate, freq) != self.nominal:
            self.nominal = (rate, freq)
            self._retune(rate * self.osc.scale, freq * self.osc.scale)
        x = self.osc.rotate(x, self.rate)
        if self.clock == "samples":
            self._publish(x)
            return len(x)
        now = time.time()
        if self.t0 is None:
            self.t0 = now
        due = (now - self.t0) * self.rate
        if self.index < due - 0.01 * self.rate:   # written late (a pause): it goes out now, the pause was silence
            self.index = int(due)
        step = max(1, min(int(self.air.lead * self.rate), self.stream.writer.capacity // 4))
        for i in range(0, len(x), step):   # paced a piece at a time: a long write never laps its own ring
            self._publish(x[i:i + step])
            ahead = self.t0 + self.index / self.rate - time.time()
            if ahead > self.air.lead:
                time.sleep(ahead - self.air.lead)
        return len(x)

    def _publish(self, x):
        if len(x):
            first = self.index == 0
            self.stream.publish(x, self.index, wall_time=self.t0 + self.index / self.rate)
            self.index += len(x)
            if first:   # (a receiver here lists the air at once, and hears it from this sample)
                self.air.announce()

    def place(self, position, velocity=None):
        """Move to `position` (metres; and `velocity`, m/s, if given): a new generation of the stream, as a retune is"""
        self.position = _vec(position)
        if velocity is not None:
            self.velocity = _vec(velocity)
        self._retune(self.rate, self.freq, pos=list(self.position), vel=list(self.velocity))

    def set_reference(self, ppm, phase_noise=None):
        """A new reference error (`ppm`) and `phase_noise`: the stream goes on at the rate and frequency it makes of what was asked"""
        self.osc = Oscillator(ppm, phase_noise, None)
        self._retune(self.nominal[0] * self.osc.scale, self.nominal[1] * self.osc.scale)

    def _retune(self, rate, freq, **info):
        if self.clock == "wall":   # after what is queued still (never overlapping it), or now
            now = time.time()
            self.t0 = now if self.t0 is None else max(now, self.t0 + self.index / self.rate)
        else:
            self.t0 += self.index / self.rate
        self.rate, self.freq, self.index = rate, freq, 0
        self.stream.retune(rate=rate, freq=freq, **info)

    def close(self):
        """The end of this channel's transmission (receivers that have seen it still hear what was written)"""
        self.stream.close()


class RxChannel:
    """One receive channel from an air: `receive` is what it hears in a block of its samples (see `pysdrlib.air`).
    Used from one thread"""
    def __init__(self, air, position=(0.0, 0.0, 0.0), velocity=(0.0, 0.0, 0.0), ppm=0.0, phase_noise=None, seed=None):
        self.air = air
        self.osc = Oscillator(ppm, phase_noise, None if seed is None else [seed, 2])
        self._pairs = {}     # segment -> the air's channel for this receiver and that transmitter
        self.position, self.velocity = _vec(position), _vec(velocity)
        self._placed = 0.0   # the time (seconds from the anchor) it was where `position` says
        self._now = 0.0      # the time of the last block
        self._warned = set()   # the streams it has said it lost the start of
        self._ignore = set()   # the names of the streams it never hears (its own transmission, for a relay)
        self._streams = {}   # segment -> (manifest, ShmReader): every stream seen, heard to its end
        self._t0 = 0.0       # the time of sample `_first`, on the clock (wall: epoch seconds)
        self._first = 0
        self._off = 0.0      # seconds from _t0 to sample _first, across rate changes since the anchor
        self._Fs = None      # the rate since _first
        self._rng = None     # the link's noise
        self._cyc = 0.0      # cycles of the link's doppler and phase, at _cyc_t seconds from the anchor
        self._freq = 0.0     # the frequency of the link's doppler now, and the `doppler` it was set to last
        self._seen_doppler = 0.0
        self._rate = 0.0     # its rate of change, as it was set for the last block
        self._number = air.receiver_number()   # which receiver of its air this is: its noise is its own
        self._cyc_t = 0.0

    def __repr__(self):
        return f"RxChannel({self.air.name!r})"

    def set_reference(self, ppm, phase_noise=None):
        """A new reference error (`ppm`) and `phase_noise`, from the next block"""
        self.osc = Oscillator(ppm, phase_noise, None)

    def place(self, position, velocity=None):
        """Move to `position` (metres; and `velocity`, m/s, if given), from the time of the last block"""
        self.position = _vec(position)
        if velocity is not None:
            self.velocity = _vec(velocity)
        self._placed = self._now

    def ignore(self, name):
        """Never hear the stream `name`"""
        self._ignore.add(name)

    def anchor(self, t0, first=0):
        """Its sample `first` is at time `t0` (seconds on its clock)"""
        self._t0, self._first, self._off = float(t0), int(first), 0.0
        self._cyc, self._cyc_t, self._freq, self._rate = 0.0, 0.0, self.air.doppler, 0.0
        self._seen_doppler = self.air.doppler
        self._placed = self._now = 0.0

    def _elapsed(self, first, rate):
        """Seconds from the anchor to sample `first`: small, so exact enough for any sample (an epoch time isn't)"""
        if self._Fs is None:
            self._Fs = rate
        elif rate != self._Fs:   # the rate changed: the samples before `first` were at the old one
            self._off += (first - self._first) / self._Fs
            self._first, self._Fs = first, rate
        return self._off + (first - self._first) / rate

    def _discover(self, clock):
        from ..shm.ring import ShmReader
        for m in self.air.channels(fresh=clock == "samples"):
            seg = m["segment"]
            if seg in self._streams or m.get("name") in self._ignore or m.get("wall_time") is None or (m.get("info") or {}).get("clock") != clock:
                continue
            try:
                self._streams[seg] = (m, ShmReader(seg))
            except (FileNotFoundError, ValueError):   # gone before we got to it
                continue

    def _forget(self, seg):
        _, r = self._streams.pop(seg)
        self._pairs.pop(seg, None)
        try:
            r.close()
        except Exception:
            pass

    def receive(self, first, n, freq, rate, clock):
        """What it hears at `freq`, `rate` in its samples first..first+n, on `clock` ("wall" or "samples"): complex64, before
        any gain of its own. Each sample is worked out at its own time, from where the radios are then, so what comes
        out never depends on how a receiver cuts the air into blocks"""
        rate, freq = float(rate) * self.osc.scale, float(freq) * self.osc.scale   # (what its reference makes of them)
        out = np.zeros(n, np.complex64)
        elapsed = self._elapsed(first, rate)
        self._discover(_clock(clock))
        air = self.air
        gain = np.float32(10 ** (-air.loss_db / 20))
        light = settings.link.LIGHT
        self._now = elapsed
        t = elapsed + np.arange(n) / rate   # the time of each sample, seconds from the anchor
        mine = self.position + np.outer(t - self._placed, self.velocity)
        for seg, (m, r) in list(self._streams.items()):
            rate_tx = float(m["rate"])
            base = self._t0 - m["wall_time"]
            info = m.get("info") or {}
            there = np.asarray(info.get("pos", (0.0, 0.0, 0.0)), np.float64) + np.outer(base + t, np.asarray(info.get("vel", (0.0, 0.0, 0.0)), np.float64))
            dist = np.sqrt(((there - mine) ** 2).sum(axis=1))
            tau = air.delay + air.delay_rate * t + dist / light     # how long each sample took to get here
            u = m["wall_index"] + (base + t - tau) * rate_tx           # where in the stream each one was sent
            k0, k1 = int(np.floor(u[0] if len(u) == 1 else u.min())) - settings.link.INTERP_TAPS // 2, int(np.ceil(u.max())) + settings.link.INTERP_TAPS // 2 + 1
            try:
                closed = r.closed   # before head: once it is closed, head is the end
                head = r.head
                if k0 + settings.link.INTERP_TAPS // 2 >= head and closed:   # heard to its end, and its transmitter is done: forgotten
                    self._forget(seg)
                    continue
                df = float(m["freq"]) - freq
                if abs(df) >= rate / 2 or k1 <= m["wall_index"] or k0 >= head:
                    continue
                oldest = head - int(m.get("capacity") or head)   # (the ring holds the last `capacity` samples)
                if oldest > max(k0, m["wall_index"]) and seg not in self._warned:
                    self._warned.add(seg)
                    warn.Dropped(f"{air.name}: transmit channel {m['name']} wrote more than its ring holds ({m.get('capacity'):,} samples) "
                                 f"before it was heard, so the start is lost: read sooner, or give the Air a larger capacity=")
                buf = read_ring(r, k0, k1)
            except ValueError:   # (the ring was let go of)
                self._forget(seg)
                continue
            if not tau.any() and rate_tx == rate:   # the same rate, nothing between: the nearest sample, on our grid
                off = int(np.floor(u[0] - k0 + 0.5))
                piece = buf[off:off + n]
            else:
                piece = _interpolate(buf, u - k0)
            # the carrier as it arrives: the transmitter's, delayed, against our oscillator's (so a delay that changes is a Doppler)
            cyc = (df * t - float(m["freq"]) * tau) % 1.0
            if cyc.any():
                piece = piece * np.exp(np.float32(2 * np.pi) * 1j * cyc.astype(np.float32))
            if air.channel is not None:   # the pair's own channel, in its own state
                fn = self._pairs.get(seg)
                if fn is None:
                    fn = self._pairs[seg] = air.channel()
                piece = np.asarray(fn(piece, first, rate), np.complex64)
                if piece.shape != (n,):
                    raise ValueError(f"the air's channel gave {piece.shape} for {n} samples")
            if air.path_loss:   # free space: (c / 4 pi d f)^2 of the power, never more than there was
                loss = np.minimum(1.0, light / (4 * np.pi * np.maximum(dist, 1e-9) * float(m["freq"])))
                piece = piece * loss.astype(np.float32)
            out += piece * gain
        if air.impaired:
            out = self._link(out, elapsed, rate)
        return self.osc.rotate(out, rate)

    def _link(self, out, elapsed, rate):
        """The air's doppler and phase on what was heard, then its noise. The shift is integrated as time goes by: its
        frequency runs on from where it was (a new `doppler` is a step in frequency, never a jump of phase; a new
        `doppler_rate` only changes how it goes on)"""
        air, n = self.air, len(out)
        if air.doppler != self._seen_doppler:
            self._seen_doppler, self._freq = air.doppler, air.doppler
        if self._freq or air.doppler_rate or air.phase or self._cyc:
            dt = elapsed - self._cyc_t   # on to this block from the last (or across a gap)
            if dt > 0:   # (at the rate it ran at since the last block: a new one is for what comes next)
                self._cyc = (self._cyc + self._freq * dt + 0.5 * self._rate * dt * dt) % 1.0
                self._freq += self._rate * dt
            self._cyc_t, self._rate = elapsed, air.doppler_rate
            s = np.arange(n) / rate
            cyc = (self._cyc + air.phase / (2 * np.pi) + self._freq * s + 0.5 * air.doppler_rate * s * s) % 1.0
            out = out * np.exp(np.float32(2 * np.pi) * 1j * cyc.astype(np.float32))
        if air.noise is not None:
            if self._rng is None:
                self._rng = np.random.default_rng(None if air.seed is None else [air.seed, self._number])
            sigma = np.float32(np.sqrt(10 ** (air.noise / 10) / 2))
            out = out + sigma * (self._rng.standard_normal(n, dtype=np.float32) + 1j * self._rng.standard_normal(n, dtype=np.float32))
        return out

    def close(self):
        for seg in list(self._streams):
            self._forget(seg)


def read_ring(r, k0, k1):
    """Samples k0..k1 of a ring (zeros where it has none: before its start, lost, or not written yet)"""
    buf = np.zeros(k1 - k0, np.complex64)
    pos = max(k0, 0)
    while pos < k1:
        at = pos - k0
        got, start = r.read(buf[at:], pos)
        if got == 0:
            if start <= pos:
                break
            pos = start
            continue
        if start > pos:   # a gap, or lapped: what was read belongs further on than where it was put
            to = start - k0
            fits = max(0, min(got, len(buf) - to))
            if fits:
                buf[to:to + fits] = buf[at:at + fits].copy()
            buf[at:min(to, len(buf))] = 0
        pos = start + got
    return buf


def _interpolate(buf, u):
    """`buf` at the (fractional) positions `u`: a windowed-sinc of `INTERP_TAPS` samples (flat to the band's edge where
    linear interpolation sags: -3 dB at a quarter of the rate, for a half sample)"""
    taps = settings.link.INTERP_TAPS
    base = np.floor(u).astype(np.int64)
    frac = (u - base).astype(np.float64)
    out = np.zeros(len(u), np.complex64)
    for m in range(1 - taps // 2, taps // 2 + 1):   # the samples base+m, each weighted by its distance from u
        x = frac - m
        w = np.sinc(x) * (0.5 + 0.5 * np.cos(np.pi * x / (taps // 2 + 1)))   # (Hann-windowed)
        out += buf[base + m] * w.astype(np.float32)
    return out
