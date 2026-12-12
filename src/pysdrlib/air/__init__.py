"""The air: a medium that devices transmit into and receive from, in one process or across processes on a machine

    lab = pysdrlib.air.Air("lab")
    tx = pysdrlib.open("sim", air="lab", transmit=True)       # a simulated radio's transmit channels go into the air
    rx = pysdrlib.open("sim", air="lab")                      # and its receive channel hears it (here, or in any process)
    tx.set_tx_freq(433.92e6); tx.set_tx_sample_rate(1e6); tx.start_tx(); tx.write(x)
    rx.initialize(freq=433.9e6, rate=2e6); rx.start_rx(); y = rx.read(65536)

An `Air` is a name and its settings (`loss_db`, the link below, `capacity`, `latency`, `directory`); it holds nothing open. What uses it
attaches channels:

- `air.tx_channel(rate, freq, clock)` → `TxChannel`: `write(samples, rate, freq, scale=1.0)` places samples in the air at their
  time. Each one is a shared-memory stream (`pysdrlib.shm.ShmStream`, named `air-<name>.<pid>-<n>`, its manifest saying
  the rate, frequency and time of its samples). A new `rate` or `freq` is a new generation of the stream.
- `air.rx_channel()` → `RxChannel`: `receive(first, n, freq, rate, clock)` is what it hears in its samples first..first+n:
  every transmit channel in the air, shifted by the difference of the frequencies, resampled to its rate, attenuated by
  the air's `loss_db`, summed. A transmit channel whose centre is beyond +-rate/2 of the receiver's is not heard. `anchor(t0,
  first)` says when its sample `first` is.

Whoever makes a channel closes it. A `Sim` with `air=` (an `Air`, or its name) makes one receive channel and a transmit
channel for each channel it transmits on, and closes them with itself; it hears its own transmission too, before its gain
and ADC (`gain_ref`, clipping), as its own tones are. Its transmit gain (the "PA" stage) scales what goes into the air.

**Time.** A channel is on one of two clocks, and channels on different clocks don't hear each other:

- `"wall"`: seconds of `time.time()`. A transmit channel is paced to its rate (`write` waits, as a radio's queue does)
  and its samples are placed at the time they go out; written late, after a pause, it starts again at the time it is
  written (the pause is silence). Processes on one machine share the clock, so a receiver in one hears a transmitter in
  another, in time. A realtime `Sim` hears the air `latency` (0.1 s) late, as a radio's transfers are, so what was just
  written is there to hear.
- `"samples"`: each counts its own samples from 0 (a `Sim` that isn't realtime: receiving from `open`, transmitting from
  its first `write`), so in one process a test is exact and repeatable: write, then `pump` the receiver.

Within a stream, time is kept relative to its first sample, so a receiver's samples are sample-exact and phase-continuous
from block to block on either clock (absolute phase isn't modelled: two receivers at different frequencies see a
transmitter at different phases).

**Lifetime.** A transmit channel's stream lasts until it is closed (on a `Sim`, `stop_tx` is silence; `close` ends it). A
receive channel that has seen a stream (it lists the air at every block on the samples clock, every 50 ms on the wall
clock) hears it to its end even after its transmitter is closed or its process gone, so one that is behind still hears it
all; one that never saw it doesn't. Each stream's ring holds `capacity` samples (default: a second); a receiver further
behind than that misses the oldest.

`airs()` lists the airs in use on this machine: those with a transmit channel open, which a transmitting `Sim` makes at
its first `write` (until then, and with only receivers, an air isn't listed). `pysdrlib.find(virtual=True)` lists a
simulated radio in each. Each transmit channel is also a `shm` stream that `pysdrlib.open("shm@air-<name>.<pid>-<n>")` receives raw (hidden from
`find()` unless `virtual=True`).

**The link.** What a receiver hears of every transmitter can be changed on its `Air`, at any time: `delay` (seconds) and
`delay_rate` (s/s: range and range rate over c), `doppler` (Hz) and `doppler_rate` (Hz/s), `phase` (radians), `noise` (dB, full
scale 0, with a `seed`) and `loss_db`. Time and frequency are what a receiver would see from a moving transmitter
(`delay_rate` stretches its time, so it is heard at a rate and frequency of its own); the shift is integrated, so a change
of `doppler` or a sweep never jumps the phase between blocks. Noise is each receiver's own. With none set a link only
attenuates.

    air = Air("lab", delay=2.5e-3, doppler=-8e3, doppler_rate=150.0, phase=0.3, noise=-40, seed=1)

**Process.** `pysdrlib air NAME` mixes the air for every wall-clock receiver in it, in a process of its own: a receiver registers
(its frequency, rate, position, reference and the link settings of its `Air`) and reads what is made for it, so mixing is off its
GIL and CPU (`Air(process=)`: None uses one if running, True needs one, False never; the sample clock always mixes in the receiver).
A channel= factory is named to the process (`--channel module:name`), not sent.

**Distance.** A `Sim` has a `position` and a `velocity` (x, y, z in metres and m/s, in one frame for the whole air, whichever you
pick; `Sim(position=...)` or `set_position`). Between each transmitter and receiver the air delays by distance / c, stretches
time by their range rate / c, and shifts the carrier by the one-way Doppler that makes (f * range rate / c, to first order) (`path_loss=True`: free-space loss).
A radio moves in a straight line at its velocity from when it was placed: an orbit is `set_position` called as often as
its path should bend. No atmosphere, antenna patterns or polarisation.

**Latency.** A realtime receiver hears the air `latency` late (0.1 s, so a channel's first samples aren't missed: more than
`poll` for a new channel in another process, plus `lead`). For a millisecond, ask, and give the sims blocks as long
(`block_samples` is 131,072 samples, 131 ms at 1 MS/s, unless set):

    air = Air("lab", latency=0.001, poll=0.001, lead=0.001)
    rx = pysdrlib.open("sim", air=air, block_samples=1000)   # 1 ms at 1 MS/s; likewise the transmitting one

It is a simulator: resampling is linear (exact when the rates are equal and nothing delays: the nearest sample, on the
time grid) and nothing is filtered, so a wideband transmitter heard by a slower receiver aliases into it; there is no
multipath. Add the receiver's own noise with the receiving `Sim`'s `noise=`.
"""
from .air import Air, airs
from .channel import RxChannel, TxChannel

__all__ = ["Air", "RxChannel", "TxChannel", "airs"]
