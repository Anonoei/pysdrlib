"""Simulated device.

A real `NativeDevice` with no hardware. A "streaming thread" hands raw int8 I/Q blocks to a compiled device with no
hardware behind it (`NullDevice`), which converts and queues them as a driver's own thread does, so everything from
there (the queue, the stream watchdog, drop reporting, `read`) is what a radio runs: it can stand in for hardware in
tests and benchmarks of pysdrlib's own layers.

    sdr = pysdrlib.device("sim")
    sdr.open(); sdr.initialize(freq=100e6, rate=10e6)
    sdr.start_rx(); samples = sdr.get_samples()

The signal is a complex tone (see `set_tone`), phase-continuous across blocks. The raw stream can
use any `convert.SampleFormat` (8-bit, 12-bit, packed, float...) to emulate different hardware.

For testing what reads it, the signal can instead be built from parts, and the stream misbehave on demand:

    sdr = Sim(tones=[(100e3, -20), {"freq": 100.5e6, "level": -10}],   # (offset Hz, dBFS), or one fixed in RF
              noise=-60,                                               # dBFS of white noise
              bursts=[{"offset": -200e3, "level": -15, "period": 0.1, "duration": 0.01}],   # QPSK bursts
              gain_ref=32,          # the levels hold at 32 dB of gain; more scales them up, and the ADC clips at full scale
              retune_delay=0.05)    # a new frequency shows 50 ms of samples after set_rx_freq (stale samples in between)
    sdr.drop(10_000)                # lose samples, as a radio's overflow: readers see a gap
    sdr.stall(2.0); sdr.resume()    # stop delivering (for 2 s, or until resume()); what would have come is lost
    sdr.disconnect()                # unplugged: once what is queued is read, read raises err.Lost

and a receiver's flaws, for what a gain search has to weigh (`Device.find_gain(goal="snr")`): with `gain_ref`, `noise`
is the front end's (it grows with the gain), and these are not:

    sdr = Sim(tones=[(100e3, -40), (130e3, -40)], noise=-100, gain_ref=30,
              adc_noise=-75,        # dBFS of noise added after the gain (the ADC's): the floor at low gain
              dc=0.01+0.005j,       # a DC offset after the gain (full scale 1)
              lo_leak=-70,          # LO leakage: a tone at DC before the gain (dBFS at gain_ref), growing with it
              oip3=-5,              # third-order distortion after the gain: two tones make products at 2f1-f2, 2f2-f1
              p1db=-20,             # a front end compressing: 1 dB less gain at -20 dBFS out, saturating smoothly
              spurs=[(250e3, -80)]) # spurs of the radio's own (offset Hz, dBFS), after the gain

Sims can share an air (`air="lab"`, `pysdrlib.air`): what one transmits, every one in it hears, in this process or
another, shifted to its frequency and resampled to its rate. The transmit gain (the "PA" stage, 0-47 dB, full scale at
47) scales what goes into it.
"""
import math
import threading
import time

import numpy as np

from .. import err
from ..base import convert
from ..air import Air
from ..air.noise import Noise
from ..base.caps import Capabilities, GainStage, Range
from ..base.lib import samples as _samples
from ..base.native import NativeDevice

TX_GAIN = GainStage(1, 0, 47, 47)   # the "PA" stage of a transmitting sim: 47 dB is full scale, each dB less is 1 dB down

class Sim(NativeDevice):
    OWN_EXTENSION = False
    NAME = "Simulated"
    CLIENT_INIT_ARGS = ("realtime", "block_samples", "tone", "channels", "transmit", "tones", "noise", "bursts", "gain_ref",
                        "retune_delay", "seed", "channel_db", "air", "adc_noise", "dc", "lo_leak", "oip3", "p1db", "spurs",
                        "position", "velocity", "ref_ppm", "phase_noise", "tx_iq", "tx_lo_leak")
    CLIENT_OPEN_ARGS = ("serial", "serial_number", "index") + CLIENT_INIT_ARGS
    REMOTE_METHODS = ("configure", "set_tone", "set_position", "set_reference", "get_tone", "drop", "stall", "resume", "disconnect", "reset_stats")
    CAPS = Capabilities(
        driver="",
        freq=[Range(1, 10_000_000_000)], default_freq=100_000_000,
        rates=[Range(1_000, 200_000_000)], default_rate=10_000_000,
        gains={"rx": {"IF": GainStage(1, 0, 40, 16), "BB": GainStage(2, 0, 62, 16)}, "tx": {}},
    )
    CAN_TRANSMIT = False
    DUPLEX = False

    SAMPLE_FORMAT = convert.INT8   # the default; `sample_format=` gives an instance its own
    BLOCK_SAMPLES = 131072  # samples per delivery: one HackRF USB transfer (256 KiB)
    BLOCK_SECONDS = 0.25    # ... and the most time one covers, so that a low rate's fits the queue and doesn't look stalled
    # A server's clients choose channels, block_samples and the rate: these bound what one sim holds to a few hundred MB
    MAX_BUFFER_SAMPLES = 2**24   # a channel's queue
    QUEUE_SAMPLES = 2**25        # the queues of all the channels together
    MAX_CHANNELS = _samples.MAX_RX_SLOTS   # what a stream's queues carry
    MAX_BLOCK_SAMPLES = 2**22    # a block, of all the channels together
    TRANSMITTED_SAMPLES = 2**23  # what `transmitted` keeps, of all the channels together ...
    TRANSMITTED_BLOCKS = 2**16   # ... in no more than this many writes a channel
    retune_delay = 0.0

    def __init__(self, realtime=True, block_samples=BLOCK_SAMPLES, tone=None, sample_format=convert.INT8, channels=1,
                 transmit=False, *, tones=None, noise=None, bursts=None, gain_ref=None, retune_delay=0.0, seed=None,
                 channel_db=None, air=None, adc_noise=None, dc=None, lo_leak=None, oip3=None, p1db=None, spurs=None,
                 position=(0.0, 0.0, 0.0), velocity=(0.0, 0.0, 0.0), ref_ppm=0.0, phase_noise=None, tx_iq=None, tx_lo_leak=None):
        """
        realtime: pace delivery to the sample rate. False delivers as fast as the host allows.
        block_samples: complex samples per callback (fewer in real time at a low rate); times channels, at most 4 Mi.
        tone: tone frequency in Hz relative to center (default rate / 8).
        sample_format: layout of the raw stream the "driver" delivers (convert.SampleFormat).
        channels: RX (and TX) channels, like a multi-channel radio: channel k is the same tone turned by k*90 degrees
        transmit: accept start_tx/write; what is written (scaled by the transmit gain) is kept per channel in `transmitted`
            (the latest `TRANSMITTED_SAMPLES`; with an `air`: sent into it instead)
        tones: instead of the one tone, these: (offset Hz, level dBFS) each, or a dict with "offset" (from the center) or
            "freq" (fixed in RF: it moves when the radio retunes) and "level"
        noise: dBFS of complex white noise added (None: none)
        bursts: QPSK bursts, dicts of "offset" or "freq", "level", "period" and "duration" (seconds), "symbol_rate" (default rate/16)
        gain_ref: total receive gain (dB) at which the levels are as given: each dB more scales the signal up one, and the
            ADC clips at full scale. None: the gain doesn't change the signal
        retune_delay: seconds of samples after `set_rx_freq` before the new frequency shows in the signal
        seed: of the noise and burst symbols
        channel_db: dB added to the built signal of each channel (a list, one per channel): channels of different strength
        air: a `pysdrlib.air.Air`, or its name: transmit into it, and hear it (see `pysdrlib.air`)
        position, velocity: where this radio is and how it moves, (x, y, z) in metres and m/s: what is between it and the
            others in its air is delayed, stretched and Doppler-shifted by their distance and range rate (`set_position`)
        ref_ppm, phase_noise: its reference's error (parts per million: its LO and its sample clock are both that much high,
            on receive and on transmit) and its phase noise, (dBc/Hz, offset Hz) (`air.oscillator.Oscillator`; `set_reference`)
        tx_iq, tx_lo_leak: what it transmits has an I/Q imbalance, (gain dB, phase degrees), and an LO leak (dBFS at the carrier)
        A receiver's flaws (none by default):
        adc_noise: dBFS of complex white noise added after the gain (with `gain_ref`, `noise` is before it)
        dc: a DC offset added after the gain (a complex number, full scale 1)
        lo_leak: dBFS of LO leakage: a tone at DC, before the gain (at `gain_ref`; it grows with the gain)
        oip3: the output third-order intercept (dBFS) of distortion after the gain: x - x|x|^2 / 10^(oip3/10)
        p1db: the output (dBFS) at which the gain has fallen 1 dB: a front end compressing smoothly (a Rapp limiter, p=2:
            x / (1 + (|x|/A)^4)^(1/4)), before the other flaws after the gain. It saturates without folding over, and
            one tone makes no new products
        spurs: tones of the radio's own after the gain, as `tones` (offset Hz, level dBFS): they don't change with it

        Every argument can also be given to `open` (so `pysdrlib.open("sim", channels=2, realtime=False)` and
        `pysdrlib.open("sim", air="lab", transmit=True)` work, and a server's `--open sim:air=lab,transmit=true`)
        """
        self._check_shape(channels, block_samples)
        self.channels = int(channels)
        self.transmit = bool(transmit)
        self.air = self._air(air)
        self.position, self.velocity = tuple(map(float, position)), tuple(map(float, velocity))
        self.ref_ppm, self.phase_noise = float(ref_ppm), phase_noise
        self.tx_iq, self.tx_lo_leak = tx_iq, tx_lo_leak
        self._air_rx = None     # the receive channel from the air (while open)
        self._air_tx = {}       # tx channel -> its transmit channel into the air
        self._tx_written = {}   # tx channel -> samples written
        self._tx_gain = {}      # tx channel -> PA gain (dB)
        self._tx_kept = {}      # tx channel -> samples in `transmitted`
        self.transmitted = {ch: [] for ch in range(self.channels)}
        self._asked = None      # the channels the driver was asked for (`_set_rx_channels`)
        super().__init__()
        self.SAMPLE_FORMAT = sample_format
        self.realtime = bool(realtime)
        self.block_samples = int(block_samples)
        self.blocks = 0         # blocks delivered since start_rx / reset_stats
        self.max_lag = 0.0      # worst seconds the producer ran behind real time
        self._tone = tone
        self._raw = None
        self._thread = None
        self._stamp = False     # stamp the next block with the time (RxMeta.hw_time)
        self._epoch = 0.0       # the wall time the sim's clock reads zero at (`set_time`)
        self._start_at = None   # the time a timed start is for
        self._stop = threading.Event()
        self._gains = [self._default_gains() for _ in range(self.channels)]
        self.channel_db = [0.0] * self.channels
        self.configure(tones=tones, noise=noise, bursts=bursts, gain_ref=gain_ref, retune_delay=retune_delay, seed=seed,
                       channel_db=channel_db, adc_noise=adc_noise, dc=dc, lo_leak=lo_leak, oip3=oip3, p1db=p1db, spurs=spurs)
        self._produced = 0          # samples per channel delivered or lost since open
        self._sim_cf = None         # the frequency the signal is at (None: the device's)
        self._pending_cf = None     # (sample index, frequency): a retune not yet showing
        self._pending_drop = []     # (sample index, count): drops still to happen
        self._deliver_lock = threading.Lock()   # a block's delivery and its count are one step, as `drop` sees them
        self._stall_until = 0.0
        self.disconnected = False
        self._make_block()

    @classmethod
    def _check_shape(cls, channels, block_samples):
        if not 1 <= int(channels) <= cls.MAX_CHANNELS:
            raise ValueError(f"channels is 1 to {cls.MAX_CHANNELS}, not {channels!r}")
        if not 1 <= int(block_samples) <= cls.MAX_BLOCK_SAMPLES // int(channels):
            raise ValueError(f"block_samples is 1 to {cls.MAX_BLOCK_SAMPLES // int(channels):,} with {int(channels)} "
                             f"channel(s), not {block_samples!r}")

    @property
    def _block(self):
        """Samples per delivery at this rate (not paced, time is nothing to a block: `block_samples`)"""
        if not self.realtime:
            return self.block_samples
        return min(self.block_samples, max(1, int(self._rx_rate * self.BLOCK_SECONDS)))

    def _rate_changed(self, rate=None):
        most = self.QUEUE_SAMPLES // len(self._rx_channels) / type(self).BUFFER_SECONDS   # the rate that fills them
        actual = self._rx_rate if rate is None else rate
        if self._ddc_rate or actual <= most:
            return super()._rate_changed(rate)
        super()._rate_changed(most)   # (sizes the queues)
        self._watchdog.set_rate(actual)

    def _reshape(self, channels, block_samples, sample_format):
        """`open`'s channels, block_samples and sample_format (None: as it was)"""
        self._check_shape(self.channels if channels is None else channels,
                          self.block_samples if block_samples is None else block_samples)
        if sample_format is not None:
            self.SAMPLE_FORMAT = convert.sample_format(sample_format)
        if block_samples is not None:
            self.block_samples = int(block_samples)
        if channels is not None and int(channels) != self.channels:
            self.channels = int(channels)
            self.transmitted = {ch: [] for ch in range(self.channels)}
            self._gains = [self._default_gains() for _ in range(self.channels)]
            self.channel_db = [0.0] * self.channels
            self._tx_written, self._tx_gain = {}, {}
            self._reset_channels()
            self._asked = None
        self._make_block()

    def _default_gains(self):
        return {n.lower(): s.default for n, s in self.CAPS.gains["rx"].items()}

    # --- simulation interface --- #
    SIGNAL = ("tone", "tones", "noise", "bursts", "gain_ref", "retune_delay", "seed", "channel_db",
              "adc_noise", "dc", "lo_leak", "oip3", "p1db", "spurs")

    def configure(self, **signal):
        """Change the signal: any of the constructor's `tone`, `tones`, `noise`, `bursts`, `gain_ref`, `retune_delay`,
        `seed` and `channel_db`, and the receiver's flaws `adc_noise`, `dc`, `lo_leak`, `oip3`, `p1db` and `spurs` (also taken by
        `open`, so `pysdrlib.open("sim", tones=...)` works). Parts beyond
        +-rate/2 of the frequency it is tuned to are not received, as a radio's filters would have it"""
        unknown = set(signal) - set(self.SIGNAL)
        if unknown:
            raise TypeError(f"Sim has no signal setting {', '.join(sorted(unknown))} (it has {', '.join(self.SIGNAL)})")
        if "tones" in signal:
            self.tones = [self._part(t) for t in (signal["tones"] or ())]
        if "noise" in signal:
            self.noise = signal["noise"]
        if "bursts" in signal:
            self.bursts = [self._part(b) for b in (signal["bursts"] or ())]
        if "gain_ref" in signal:
            self.gain_ref = signal["gain_ref"]
        for flaw in ("adc_noise", "lo_leak", "oip3", "p1db"):
            if flaw in signal:
                setattr(self, flaw, None if signal[flaw] is None else float(signal[flaw]))
        if "dc" in signal:
            self.dc = None if signal["dc"] is None else complex(signal["dc"])
        if "spurs" in signal:
            self.spurs = [self._part(t) for t in (signal["spurs"] or ())]
            if any("freq" in t for t in self.spurs):
                raise ValueError("sim spurs are the radio's own: they sit at an 'offset' from its tuning")
        if "retune_delay" in signal:
            self.retune_delay = float(signal["retune_delay"] or 0.0)
        if "seed" in signal or not hasattr(self, "_rng"):
            self._seed = signal.get("seed")
            self._rng = np.random.default_rng(self._seed)   # (the bursts' symbols)
            self._noise, self._adc_noise = Noise(self._seed, 0), Noise(self._seed, 1)
        if signal.get("channel_db") is not None:
            if len(signal["channel_db"]) != self.channels:
                raise ValueError(f"channel_db needs one value per channel ({self.channels})")
            self.channel_db = [float(v) for v in signal["channel_db"]]
        if "tone" in signal:
            self.set_tone(signal["tone"])

    def set_position(self, position, velocity=None):
        """Move to `position` (x, y, z metres; and `velocity`, m/s, if given): what is between this radio and the others in its
        air is delayed by the distance from now on (a transmitter's samples already in the air keep where it was)"""
        self.position = tuple(map(float, position))
        if velocity is not None:
            self.velocity = tuple(map(float, velocity))
        if self._air_rx is not None:
            self._air_rx.place(self.position, self.velocity)
        for tx in self._air_tx.values():
            tx.place(self.position, self.velocity)

    def set_reference(self, ppm=0.0, phase_noise=None):
        """A new reference: `ppm` (its LO and sample clock both that much high) and `phase_noise` ((dBc/Hz, offset Hz), None: none),
        for what it receives from the air and what it transmits into it from now on"""
        self.ref_ppm, self.phase_noise = float(ppm), phase_noise
        if self._air_rx is not None:
            self._air_rx.set_reference(self.ref_ppm, phase_noise)
        for tx in self._air_tx.values():
            tx.set_reference(self.ref_ppm, phase_noise)

    def _tx_flaws(self, x):
        """What the transmitter makes of `x`: its I/Q imbalance, y = a x + b conj(x) with a = (1 + g e^-jp) / 2 and
        b = (1 - g e^jp) / 2 (g the gain ratio, p the phase error), then its LO leak, a constant"""
        if self.tx_iq is not None:
            g, p = 10 ** (self.tx_iq[0] / 20), np.deg2rad(self.tx_iq[1])
            a, b = (1 + g * np.exp(-1j * p)) / 2, (1 - g * np.exp(1j * p)) / 2
            x = (np.complex64(a) * x + np.complex64(b) * np.conj(x)).astype(np.complex64)
        if self.tx_lo_leak is not None:
            x = x + np.complex64(10 ** (self.tx_lo_leak / 20))
        return x

    def set_tone(self, freq):
        """Tone frequency in Hz relative to center. Rounded so whole cycles fit in a block."""
        self._tone = freq
        self._make_block()
    def get_tone(self):
        return self._actual_tone

    def drop(self, count, after=0):
        """Lose `count` samples (of every channel), as a radio's overflow: readers see a gap. after: once this many more
        samples are delivered (rounded up to a whole block), so a drop can land inside a read"""
        with self._deliver_lock:
            self._pending_drop.append((self._produced + int(after), int(count)))

    def stall(self, seconds=None):
        """Stop delivering, for `seconds` (None: until `resume`). The samples the radio would have delivered meanwhile
        are lost (a gap), as a real one overflows while nobody takes its transfers"""
        self._stall_until = float("inf") if seconds is None else time.monotonic() + float(seconds)

    def resume(self):
        """End a `stall`"""
        if not self.disconnected:
            self._stall_until = 0.0

    def disconnect(self):
        """As if the radio were unplugged: it stops delivering for good, and once what is queued has been read, `read`
        raises err.Lost"""
        self.disconnected = True
        self.stall()

    def _rx_lost(self):
        return "disconnected (Sim.disconnect): close it, and open it again" if self.disconnected else None

    @property
    def stalled(self):
        return time.monotonic() < self._stall_until

    def _note(self, *args, **kwargs):
        # A block being made when a setting changed may be from before it: let it be queued first, so that a flush
        # discards it and it can't pass for one made since. (A radio's transfers in flight are its settling time)
        with self._deliver_lock:
            super()._note(*args, **kwargs)

    def pump(self, blocks=1):
        """Deliver `blocks` blocks synchronously from the calling thread, not paced.
        For deterministic tests/benchmarks; not allowed while streaming."""
        if self.state["rx"]:
            raise RuntimeError("pump() can't be used while streaming")
        self._ensure_open("pump")
        for _ in range(blocks):
            self._deliver()

    def reset_stats(self):
        self.blocks = 0
        self.max_lag = 0.0
        self._dropped_reported = 0
        self.device.reset_rx_stats()

    @property
    def dropped(self):
        """Samples discarded because the consumer fell behind"""
        return self.device.rx_stats()["dropped"]

    # --- driver-style plumbing --- #
    @staticmethod
    def _part(spec):
        if isinstance(spec, dict):
            part = dict(spec)
        else:
            offset, level = spec
            part = {"offset": offset, "level": level}
        if ("offset" in part) == ("freq" in part):
            raise ValueError(f"a sim signal part needs one of 'offset' or 'freq': {spec!r}")
        part.setdefault("level", -6.0)
        return part

    @staticmethod
    def _air(air):
        return air if isinstance(air, Air) or air is None else Air(str(air))

    @property
    def _synthetic(self):
        return bool(self.tones or self.bursts or self.noise is not None or self.gain_ref is not None
                    or any(self.channel_db) or self.air is not None or self._flawed)

    @property
    def _flawed(self):
        return bool(self.spurs) or any(v is not None for v in (self.adc_noise, self.dc, self.lo_leak, self.oip3, self.p1db))

    @property
    def _clock(self):
        """The air's clock this sim is on: the wall clock when realtime, else its own samples"""
        return "wall" if self.realtime else "samples"

    def _center(self, index):
        """The frequency the signal is at, at sample `index` (a delayed retune switches there)"""
        pending = self._pending_cf
        if pending is not None and index >= pending[0]:
            self._sim_cf, self._pending_cf = pending[1], None
        return self._sim_cf if self._sim_cf is not None else self._rx_freq

    def _offset(self, part, freq):
        return part["offset"] if "offset" in part else part["freq"] - freq

    def _in_band(self, part, freq, fs):
        """Within +-rate/2 of the tuning: beyond, a radio's filters remove it (it would alias in otherwise)"""
        return abs(self._offset(part, freq)) < fs / 2

    @property
    def _gain(self):   # channel 0's stages
        return self._gains[0]

    def _heard_channels(self):
        """The channel whose signal each slot of the stream carries: as the driver was asked"""
        asked = self._asked
        return asked if asked is not None and len(asked) == len(self.rx_channels) else self.rx_channels

    def _received(self, x, ch):
        """Channel `ch`'s samples of the built signal `x` (the block being made, from sample `_produced`): turned by
        ch*90 degrees, scaled by its gain, with the receiver's flaws, clipped as an ADC would"""
        scale = 10 ** (self.channel_db[ch] / 20) * np.exp(0.5j * np.pi * ch)
        gain = 1.0
        if self.gain_ref is not None:
            gain = 10 ** ((sum(self._gains[ch].values()) - self.gain_ref) / 20)
        out = np.empty(len(x), np.complex64)
        _samples.receiver_flaws(
            out, x, np.complex64(scale * gain),
            leak=None if self.lo_leak is None else 10 ** (self.lo_leak / 20) * gain,
            # (the input amplitude giving p1db out is 0.874 A, and out is 1 dB under it)
            a2=0.0 if self.p1db is None else (10 ** ((self.p1db + 1) / 20) / 0.8744) ** 2,
            oip3=0.0 if self.oip3 is None else 10 ** (self.oip3 / 10),
            dc=None if self.dc is None else complex(self.dc))
        for t in self.spurs or ():
            if abs(t["offset"]) < self._rx_rate / 2:
                self._add_tone(out, t["offset"] / self._rx_rate, self._produced, 10 ** (t["level"] / 20))
        if self.adc_noise is not None:
            self._adc_noise.add(out, np.sqrt(10 ** (self.adc_noise / 10) / 2))
        _samples.clip_unit(out)
        return out

    def _synth(self, first, n):
        """`n` samples of the built signal from sample `first`, before gain and the ADC"""
        pending = self._pending_cf
        if pending is not None and first < pending[0] < first + n:   # a retune lands inside: two pieces
            cut = pending[0] - first
            return np.concatenate((self._synth(first, cut), self._synth(first + cut, n - cut)))
        freq, fs = self._center(first), self._rx_rate
        idx = first + np.arange(n, dtype=np.float64)
        out = np.zeros(n, dtype=np.complex64)
        tones = self.tones or ([] if self.bursts or self.noise is not None or self.air is not None else
                               [{"offset": self._tone if self._tone is not None else fs / 8, "level": 20 * np.log10(0.5)}])
        for t in tones:
            if not self._in_band(t, freq, fs):
                continue
            self._add_tone(out, self._offset(t, freq) / fs, first, 10 ** (t["level"] / 20))
        for b in self.bursts:
            if not self._in_band(b, freq, fs):
                continue
            period, duration = max(1, int(b["period"] * fs)), int(b["duration"] * fs)
            on = (idx % period) < duration
            if not on.any():
                continue
            sps = max(1, int(fs / b.get("symbol_rate", fs / 16)))
            sym = (idx // sps).astype(np.int64)
            sym -= sym[0]
            qpsk = np.exp(1j * (np.pi / 4 + np.pi / 2 * self._rng.integers(0, 4, sym[-1] + 1))).astype(np.complex64)[sym]
            carrier = np.zeros(n, np.complex64)
            self._add_tone(carrier, self._offset(b, freq) / fs, first, 1.0)
            out += on * 10 ** (b["level"] / 20) * qpsk * carrier
        if self.noise is not None:
            self._noise.add(out, np.sqrt(10 ** (self.noise / 10) / 2))
        if self.air is not None:
            out += self._air_rx.receive(first, n, freq, fs, self._clock)
        return out

    @staticmethod
    def _add_tone(out, cycles, first, amp):
        """out += amp exp(2j pi cycles k), k from sample `first`: the phase is wrapped to one cycle in float64 (exact for
        any sample index), then evaluated in float32"""
        _samples.tone_add(out, float(first), float(cycles), float(amp))

    def _lose(self, count):
        if count > 0:
            for slot in range(len(self.rx_channels)):
                self.device.skip_rx(int(count), slot)
            self._produced += int(count)

    def _make_block(self):
        n = self._block
        tone = self._tone if self._tone is not None else self._rx_rate / 8
        cycles = (int(round(tone * n / self._rx_rate)) + n // 2) % n - n // 2  # wrap into [-n/2, n/2)
        self._actual_tone = cycles * self._rx_rate / n
        phase = 2j * np.pi * cycles * np.arange(n) / n
        self._raws = [self.SAMPLE_FORMAT.from_complex64((0.5 * np.exp(phase + 0.5j * np.pi * ch)).astype(np.complex64))
                      for ch in range(self.channels)]
        self._raw = self._raws[0]
        self._built = (n, self._raws)   # together: the streaming thread takes both at once

    def _deliver(self):
        """What a driver's streaming thread does with a transfer: every channel's block, each to its slot"""
        with self._deliver_lock:
            self._deliver_block()

    def _deliver_block(self):
        if self._stamp:   # a radio with a clock (as a USRP): its time of the stream's first sample
            self._stamp = False
            now = self._get_time() if self._start_at is None else self._start_at
            self._start_at = None
            for slot in range(len(self.rx_channels)):
                self.device.stamp_rx(now, slot)
        if self._pending_drop:
            due = [d for d in self._pending_drop if d[0] <= self._produced]
            self._pending_drop = [d for d in self._pending_drop if d[0] > self._produced]
            self._lose(sum(n for _, n in due))
        if self._synthetic:
            n = self._block
            x = self._synth(self._produced, n)
            raws = {ch: self.SAMPLE_FORMAT.from_complex64(self._received(x, ch)) for ch in set(self._heard_channels())}
        else:
            n, raws = self._built
        for slot, ch in enumerate(self._heard_channels()):
            self.device.dispatch_rx(raws[ch], None, slot)
        self._produced += n
        self.blocks += 1

    def _run(self):
        if self._start_at is not None:   # a timed start: nothing before the time
            while not self._stop.is_set() and self._get_time() < self._start_at:
                self._stop.wait(min(0.01, max(0.0, self._start_at - self._get_time())))
        next_t = time.perf_counter()
        while not self._stop.is_set():
            if self.stalled:
                began = time.perf_counter()
                while self.stalled and not self._stop.is_set():
                    self._stop.wait(min(0.01, max(0.0, self._stall_until - time.monotonic())))
                if self.realtime:   # what the radio produced meanwhile overflowed it
                    with self._deliver_lock:
                        self._lose(int((time.perf_counter() - began) * self._rx_rate))
                next_t = time.perf_counter()
                continue
            self._deliver()
            if self.realtime:
                next_t += self._block / self._rx_rate
                delay = next_t - time.perf_counter()
                if delay > 0:
                    self._stop.wait(delay)
                else:
                    self.max_lag = max(self.max_lag, -delay)
            else:
                time.sleep(0)  # let the consumer thread run

    def _open(self, serial_number=None, index=None, realtime=None, air=None, transmit=None, channels=None,
              block_samples=None, sample_format=None, **signal):
        """realtime, air, transmit, channels, block_samples, sample_format: as the constructor's (None: as it was given).
        signal: as `configure`'s (anything else raises TypeError). serial_number and index pick a unit on a radio: a sim
        is any unit asked for"""
        self._reshape(channels, block_samples, sample_format)
        self.configure(**signal)
        if realtime is not None:
            self.realtime = bool(realtime)
        if air is not None:
            self.air = self._air(air)
        if transmit is not None:
            self.transmit = bool(transmit)
        if self.air is not None:
            self._air_rx = self.air.rx_channel(self.position, self.velocity, self.ref_ppm, self.phase_noise, self._seed, self._clock)   # (on the samples clock its sample 0 is at 0)
        dev = _samples.NullDevice()
        fmt = self.SAMPLE_FORMAT
        dev.set_format(fmt.kind, fmt.bits, fmt.storage, fmt.packed)
        self.device = dev
        self._rate_changed()   # a queue from the start, for pump()
        return dev
    def _close(self):
        if self.state["rx"]:
            self.stop_rx()
        for tx in self._air_tx.values():   # (a transmission lasts until the sim is closed: a receiver behind hears it all)
            tx.close()
        self._air_tx = {}
        if self._air_rx is not None:
            self._air_rx.close()
            self._air_rx = None
        for tap in list(self._taps):   # (as `NativeDevice._close`: they don't outlive the radio)
            tap.close()
        self.device.close()
        self.disconnected, self._stall_until = False, 0.0   # opened again, it is plugged in

    def _start_rx(self):
        self._make_block()   # (for `realtime` and the rate as they are now)
        super()._start_rx()
        self._stamp = True
        if self._air_rx is not None and self.realtime:
            # A block is delivered as its last sample is taken (a radio's transfer): it covers the time just before, and
            # the air is heard `latency` late
            self._air_rx.anchor(time.time() - self._block / self._rx_rate - self.air.latency, self._produced)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="pysdrlib-sim", daemon=True)
        self._thread.start()
    def _stop_rx(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        super()._stop_rx()

    def _start_stream(self, at):
        self._start_at = at   # (the producer waits for it)
        self.device.start_rx()
    def _get_time(self):
        return time.time() - self._epoch
    def _set_time(self, seconds, at_pps):
        if self.air is not None:
            raise err.NotSupported("a simulated radio in an air keeps the air's time, the wall clock")
        self._epoch = (math.ceil(time.time()) if at_pps else time.time()) - seconds

    def _capabilities(self, caps):
        caps.hardware_time = True
        caps.timed_start = self.air is None
        caps.channels = {"rx": self.channels, "tx": self.channels if self.transmit else 0}
        caps.full_duplex = bool(self.transmit)
        if self.transmit:
            caps.gains["tx"] = {"PA": TX_GAIN}
        return caps
    def _set_rx_channels(self, channels):
        if self.state["rx"]:
            raise RuntimeError("stop_rx() before changing the channels")
        self._asked = tuple(channels)   # slot k carries what the k-th asked for hears (see `set_rx_order`)
    def _set_tx_channels(self, channels):
        pass

    # the transmit side: a sink that keeps what was written
    def _start_tx(self):
        pass
    def _stop_tx(self):
        pass
    def _tx_check(self):
        pass
    def _tx_write(self, samples, timeout, slot=0):
        ch = self.tx_channels[slot]
        self._tx_written[ch] = self._tx_written.get(ch, 0) + len(samples)
        scale = 10 ** ((self._tx_gain.get(ch, TX_GAIN.max) - TX_GAIN.max) / 20)
        samples = self._tx_flaws(np.asarray(samples, dtype=np.complex64))
        if self.air is None:
            x = np.array(samples, dtype=np.complex64)
            self._keep(ch, x * np.float32(scale) if scale != 1 else x)
            return len(samples)
        rate = self.get_tx_sample_rate(ch) or self._rx_rate
        freq = self.get_tx_freq(ch)
        freq = self._rx_freq if freq is None else freq
        tx = self._air_tx.get(ch)
        if tx is None:
            tx = self._air_tx[ch] = self.air.tx_channel(rate, freq, self._clock, self.position, self.velocity, self.ref_ppm, self.phase_noise, self._seed)
        tx.write(samples, rate, freq, scale=scale)
        return len(samples)

    def _keep(self, ch, x):
        """Add `x` to `transmitted`, dropping the oldest writes past the limit (a server's client writes without end)"""
        kept, most = self.transmitted[ch], self.TRANSMITTED_SAMPLES // self.channels
        if len(x) > most:
            x = x[-most:].copy()
        total = (self._tx_kept.get(ch, 0) if kept else 0) + len(x)   # (emptied by whoever reads it: count again)
        kept.append(x)
        drop = 0
        while total > most or len(kept) - drop > self.TRANSMITTED_BLOCKS:
            total -= len(kept[drop])
            drop += 1
        del kept[:drop]
        self._tx_kept[ch] = total

    def set_tx_pa_gain(self, gain=None, channel=0):
        """TX PA gain [dB], 0-47 in 1 dB steps (default 47: what is written goes out at full scale; each dB less, 1 dB
        down). None: the default. `channel`: which channel's. Returns the gain set"""
        self._ensure_open("set_tx_pa_gain")
        self._check_channel("tx", channel)
        return self._set_gain_stage("tx", "PA", gain, self._set_tx_pa_gain, channel)
    def _set_tx_pa_gain(self, gain, channel=0):
        self._tx_gain[channel] = gain
    def _tx_stats(self, slot=0):
        written = self._tx_written.get(self.tx_channels[slot], 0)
        return {"written": written, "sent": written, "underruns": 0, "pending": 0}

    def _set_rx_sample_rate(self, rate, channel=0):
        self._make_block()
        self._rate_changed()   # while receiving too, as on a radio: the queue and the watchdog are the rate's
        if self.state["rx"]:
            self._stamp = True   # the new queue gets the time again
    def _set_rx_freq(self, freq, channel=0):
        if self.retune_delay > 0 and self._sim_cf is not None:
            self._pending_cf = (self._produced + int(self.retune_delay * self._rx_rate), float(freq))
        else:
            self._sim_cf, self._pending_cf = float(freq), None

    # Generic gain splits a total across the stages; the stages are the device-specific controls.
    def _set_rx_gain(self, gain, channel=0):
        rtr = {"if": None, "bb": None}
        stages = self.CAPS.gains["rx"]
        if gain == "default":
            if_gain, bb_gain = stages["IF"].default, stages["BB"].default
        else:
            if_gain = min(gain, stages["IF"].max)
            bb_gain = min(gain - if_gain, stages["BB"].max)
        rtr["if"] = self.set_rx_if_gain(if_gain, channel=channel)
        rtr["bb"] = self.set_rx_bb_gain(bb_gain, channel=channel)
        return rtr
    def _set_rx_if_gain(self, gain, channel=0):
        self._gains[channel]["if"] = gain
    def _set_rx_bb_gain(self, gain, channel=0):
        self._gains[channel]["bb"] = gain
