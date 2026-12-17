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
47) scales what goes into it. In a realtime air a sim has a clock to start by (`caps.timed_start`, and transmitting `caps.timed_tx`):
`start_rx(at=)` and `start_tx(at=)` line up on the wall clock, and what it hears of its own transmission comes back after
the air's `latency` (and the distance, `set_position`), `loss_db` and the transmit gain down: a loopback to test a timed
transmit-and-receive (`measure_tx_rx_latency`) with no radio.
"""
import math
import threading
import time

import numpy as np

from .. import err
from ..air.noise import Noise
from ..base import convert
from ..base.caps import Capabilities, GainStage, Range
from ..base.lib import samples as _samples
from ..base.native import NativeDevice
from ._hooks import TX_GAIN, _Hooks  # noqa: F401 (TX_GAIN is read from here)


class Sim(_Hooks, NativeDevice):
    OWN_EXTENSION = False
    NAME = "Simulated"
    CLIENT_INIT_ARGS = ("realtime", "block_samples", "tone", "channels", "transmit", "tones", "noise", "bursts", "gain_ref",
                        "retune_delay", "seed", "channel_db", "air", "adc_noise", "dc", "lo_leak", "oip3", "p1db", "spurs",
                        "position", "velocity", "ref_ppm", "phase_noise", "tx_iq", "tx_lo_leak",
                        "tx_queue")
    CLIENT_OPEN_ARGS = ("serial", "serial_number", "index") + CLIENT_INIT_ARGS
    REMOTE_METHODS = ("configure", "set_tone", "set_position", "set_reference", "get_tone", "drop", "stall", "resume", "disconnect", "reset_stats", "set_locked", "overload")
    CAPS = Capabilities(
        driver="", loss_detection="complete",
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
                 position=(0.0, 0.0, 0.0), velocity=(0.0, 0.0, 0.0), ref_ppm=0.0, phase_noise=None, tx_iq=None, tx_lo_leak=None,
                 tx_queue=None, stall_timeout=None):
        """
        realtime: pace delivery to the sample rate. False delivers as fast as the host allows.
        stall_timeout: seconds without samples before `read` raises `err.StreamStalled` (None: the default; see `NativeDevice`)
        block_samples: complex samples per callback (fewer in real time at a low rate); times channels, at most 4 Mi.
        tone: tone frequency in Hz relative to center (default rate / 8).
        sample_format: layout of the raw stream the "driver" delivers (convert.SampleFormat).
        channels: RX (and TX) channels, like a multi-channel radio: channel k is the same tone turned by k*90 degrees
        transmit: accept start_tx/write; what is written (scaled by the transmit gain) is kept per channel in `transmitted`
            (the latest `TRANSMITTED_SAMPLES`; with an `air`: sent into it instead)
        tx_queue: transmit as a radio does, through a queue of this many seconds: `write` waits while it is full, what
            it holds goes out at the transmit rate (whatever `realtime` says), and `stop_tx()` or `close()` without
            draining drops what hasn't gone: it is never in `transmitted` or the air. None: `write` sends at once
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
        self._lock_flags = {"ref_locked": True, "lo_locked": True}   # (`set_locked`)
        self._forced_overload = None   # (`overload`)
        self._tx_dropped = {}   # tx channel -> samples a stop dropped from the queue
        self._txq = None        # the transmit queue, while transmitting through one
        self.tx_queue = self._tx_seconds(tx_queue)
        self.transmitted = {ch: [] for ch in range(self.channels)}
        self._asked = None      # the channels the driver was asked for (`_set_rx_channels`)
        super().__init__()
        if stall_timeout is not None:
            self.stall_timeout = stall_timeout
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
        self._tx_start = None   # the time the next write into the air leaves at (`start_tx(at=)`)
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

    @staticmethod
    def _tx_seconds(tx_queue):
        if tx_queue is None:
            return None
        seconds = float(tx_queue)
        if not 0 < seconds < float("inf"):
            raise ValueError(f"tx_queue is a number of seconds above 0, not {tx_queue!r}")
        return seconds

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
            self._tx_written, self._tx_gain, self._tx_dropped = {}, {}, {}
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
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (count, after)):
            raise err.InvalidValue(f"drop: count and after are numbers of samples, not {count!r}, {after!r}")
        with self._deliver_lock:
            self._pending_drop.append((self._produced + int(after), int(count)))

    def stall(self, seconds=None):
        """Stop delivering, for `seconds` (None: until `resume`). The samples the radio would have delivered meanwhile
        are lost (a gap), as a real one overflows while nobody takes its transfers"""
        self._stall_until = float("inf") if seconds is None else time.monotonic() + float(seconds)

    def set_locked(self, ref=None, lo=None):
        """Make the radio report its reference (`ref`) or synthesizers (`lo`) locked (True) or not (False), as `sensors` and
        so `RxMeta.ref_locked` and the "unlocked"/"locked" events say (None: leave as it is; both start locked)"""
        for name, value in (("ref_locked", ref), ("lo_locked", lo)):
            if value is not None:
                self._lock_flags[name] = bool(value)

    def overload(self, share=1.0):
        """The next block read reports `share` of its samples at full scale (`RxMeta.overload`, an "overload" event), as
        if a strong signal outside the band overloaded the converter"""
        self._forced_overload = float(share)

    def take_rx_overload(self, channels, who="find_gain"):
        if self._forced_overload is not None and who == "read":
            share, self._forced_overload = self._forced_overload, None
            return [share] * len(channels)
        return super().take_rx_overload(channels, who)

    def _sensors(self, channel):
        return {}

    def _standard_sensors(self, raw, channel):
        return dict(self._lock_flags)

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
