"""`Air`: a medium's name and settings, and the transmit channels in it"""
import threading
import time

from . import settings

PREFIX = "air-"           # an air's streams are named air-<name>.<pid>-<n>
_news = {}                # (directory, name) -> how many transmit channels began in this process


class Air:
    """A shared medium: a name (letters, digits, `_`, `-`), the streams under `air-<name>.` in the shm directory.

    The link: what a receiver of this `Air` hears of every transmitter, set at any time (the air is a medium, whatever
    the band or the distance):

    - loss_db: attenuation from any transmitter to any receiver.
    - delay: seconds of propagation (range / c), and delay_rate: its change, seconds per second (range rate / c: positive
      is receding, so time stretches). Fractional samples are interpolated.
    - doppler: a frequency shift in Hz, doppler_rate: its change in Hz/s. Both are phase-continuous (the shift is
      integrated, never restarted); a frequency error of a local oscillator is the same thing.
    - phase: a constant rotation, in radians.
    - noise: the power of white noise added to what a receiver hears, in dB (full scale = 0), None for none. seed: its seed.

    channel: a factory, called with no arguments once for each transmitter and receiver pair, for a function
    `fn(samples, first, rate) -> samples` that is that pair's own channel (fading, multipath, a filter: anything with memory,
    which it keeps in the object the factory made). `samples` are what the receiver heard of that transmitter, delayed and
    shifted as above, at the receiver's rate (complex64); `first` is the index of the first one among the receiver's
    samples; `rate` is its sample rate. It is called for every block in order (a block it isn't in is not shown to it), and
    the answer is as long as `samples`. Cut into blocks as you like, what it hears should not change: keep your state by `first`.

    process: None: a receiver of a wall-clock air has the air's process mix for it if one is running (`pysdrlib air NAME`),
    else mixes for itself; True: it must; False: never (the sample clock always mixes for itself).

    Distance: every transmit channel and receive channel has a position and a velocity (metres, m/s: a `Sim`'s `position` and
    `velocity`), and between each pair the air delays by distance / c, stretches time by their range rate / c, and shifts the
    carrier by the Doppler that range rate makes, on top of the settings above (so `delay=` is a delay of the whole link, as
    a cable or processing). path_loss: also attenuate by the free-space loss of the distance, at the transmitter's frequency
    (20 log10(4 pi d / lambda) dB: ITU-R *Handbook on Satellite Communications* (3rd ed.) §2.1, eq. 17; `loss_db` is added to it).

    Timing: latency is how late a realtime receiver hears the air: at least `poll` (seconds between looks for new transmit
    channels, 0.05; one in the same process is seen at once) + `lead` (seconds a transmit channel runs ahead of now, 0.05)
    to hear a transmission from its first sample. `latency=0.001, poll=0.001, lead=0.001` is 1 ms late. capacity: samples each transmit channel's ring holds (default: a second).
    directory: the shm directory (`pysdrlib.shm.stream.stream_dir`).

    It holds nothing open: two `Air`s of one name (in one process or two) are the same air, though each keeps its own
    settings (set the link on the one a receiver uses)."""
    def __init__(self, name="sim", directory=None, loss_db=0.0, capacity=None, latency=0.1, poll=None, lead=None,
                 delay=0.0, delay_rate=0.0, doppler=0.0, doppler_rate=0.0, phase=0.0, noise=None, seed=None, path_loss=False, channel=None, process=None):
        if not name or not all(c.isalnum() or c in "_-" for c in name):
            raise ValueError(f"{name!r}: an air's name is letters, digits, '_' and '-'")
        self.name, self.directory = name, directory
        self.loss_db, self.capacity, self.latency = float(loss_db), capacity, float(latency)
        self.poll = settings.air.LIST_SECONDS if poll is None else float(poll)
        self.lead = settings.channel.LEAD if lead is None else float(lead)
        self.delay, self.delay_rate, self.doppler, self.doppler_rate = float(delay), float(delay_rate), float(doppler), float(doppler_rate)
        self.phase, self.noise, self.seed = float(phase), None if noise is None else float(noise), seed
        self.path_loss = bool(path_loss)
        self.channel = channel
        self.process = process
        self.prefix = f"{PREFIX}{name}."
        self._receivers = 0
        self._lock = threading.Lock()
        self._listing, self._listed, self._seen = [], 0.0, -1

    @property
    def delay(self):
        return self._delay

    @delay.setter
    def delay(self, seconds):
        if seconds < 0:
            raise ValueError(f"delay is seconds of propagation (0 or more), not {seconds!r}")
        self._delay = float(seconds)

    @property
    def impaired(self) -> bool:
        """Whether the link does anything to what it carries but attenuate it"""
        return bool(self.delay or self.delay_rate or self.doppler or self.doppler_rate or self.phase or self.noise is not None)

    def receiver_number(self) -> int:
        # (a receive channel's number: its noise is its own)
        self._receivers += 1
        return self._receivers - 1

    def __repr__(self):
        return f"Air({self.name!r})"

    def channels(self, fresh=True) -> list:
        """The manifests of the transmit channels in this air (`fresh=False`: a listing up to `poll` seconds old will do)"""
        key = (self.directory, self.name)
        with self._lock:
            news = _news.get(key, 0) != self._seen   # a transmit channel here began since: no waiting for the poll
            if fresh or news or time.monotonic() - self._listed > self.poll:
                from ..shm.stream import streams
                self._seen = _news.get(key, 0)
                self._listing = streams(self.directory, prefix=self.prefix)
                self._listed = time.monotonic()
            return self._listing

    def announce(self):
        """A transmit channel of this air in this process began (receivers here list the air at their next look)"""
        key = (self.directory, self.name)
        _news[key] = _news.get(key, 0) + 1

    def tx_channel(self, rate, freq, clock="wall", position=(0.0, 0.0, 0.0), velocity=(0.0, 0.0, 0.0), ppm=0.0, phase_noise=None, seed=None):
        """A transmit channel into this air, at `rate` and `freq`, on `clock` ("wall" or "samples"), where it is
        (`position`, metres) and how it moves (`velocity`, m/s), from a reference of `ppm` and `phase_noise`
        (`oscillator.Oscillator`). Close it when done"""
        from .channel import TxChannel
        return TxChannel(self, rate, freq, clock, position, velocity, ppm, phase_noise, seed)

    def rx_channel(self, position=(0.0, 0.0, 0.0), velocity=(0.0, 0.0, 0.0), ppm=0.0, phase_noise=None, seed=None, clock="wall"):
        """A receive channel from this air, where it is, how it moves and its reference (see `tx_channel`), on `clock`: with an
        air process running (`process`) a "wall" one has the process do its mixing. Close it when done"""
        from .channel import RxChannel
        if clock == "wall" and self.process is not False:
            from . import process
            info = process.running(self)
            if info is not None:
                return process.RemoteRx(self, info, position, velocity, ppm, phase_noise, seed)
            if self.process:
                from .. import err
                raise err.NoDevice(f"the air {self.name!r} has no process running: `pysdrlib air {self.name}`")
        return RxChannel(self, position, velocity, ppm, phase_noise, seed)


def airs(directory=None) -> dict:
    """{name: [manifests of its transmit channels]} of the airs on this machine with a transmit channel open (receivers
    alone leave no trace)"""
    from ..shm.stream import streams
    found = {}
    for m in streams(directory, prefix=PREFIX):
        name = (m.get("info") or {}).get("air")
        if name:
            found.setdefault(name, []).append(m)
    return found
