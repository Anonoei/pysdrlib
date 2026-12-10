"""A tap on a receive stream: another channel from the same radio, with its own centre and rate

One radio, several signals at once: each tap is a DDC of its own on the stream the hardware delivers (before the
stream's own rate is made), into a queue of its own. It needs `NativeDevice`'s software DDC (not a radio whose DDC is
its own, as the RX-888's). Over a server a tap is hosted as a device of its own (`RemoteDevice.open_rx_tap`).

    with sdr.open_rx_tap(offset=-1.2e6, rate=200e3) as fm:     # 1.2 MHz below the radio's tuned frequency
        air = sdr.open_rx_tap(offset=+2.5e6, rate=25e3)
        sdr.start_rx()
        x = fm.read(200_000, timeout=2)                        # complex64, `fm.rate` samples a second
        y = air.read(25_000, timeout=2)

The radio's rate must hold both, with room at the edges (`sdr.get_rx_sample_rate()`, and the DDC's source when it makes
it). A tap follows the radio's tuning (`tap.freq` is the radio's plus its offset), and a change of the radio's rate
makes it again, discarding what it had queued. A rate that leaves it no room (its centre beyond what the stream holds) ends
its stream for now: it reads nothing (`waiting`) and is made again by a rate that fits it; `close` ends it for good.
"""
import math
import threading
import time

import numpy as np

from .. import err, warn
from ..base import convert
from . import settings
from .caps import Capabilities, Range
from .lib import samples as _samples
from .native import NativeDevice


class RxTap:
    """One tap (`NativeDevice.open_rx_tap`). Close it with `close()`, or leave its `with`; it ends with the device"""

    def __init__(self, sdr, host, channel, offset, rate, buffer):
        self._sdr = sdr
        self._host = host   # what the radio gives it to work with (`NativeDevice.open_rx_tap`)
        self._channel = channel
        self._buffer = buffer
        self._rate = float(rate)
        self._offset = float(offset)
        self._id = None
        self._lost = 0
        self._make()

    # --- the radio's side --- #
    def _make(self):
        """(Again, for a new rate in) the extension's tap"""
        sdr = self._sdr
        in_rate = float(self._host.in_rate())
        pass_, atten = sdr.ddc_bandwidth / 2, sdr.ddc_rejection
        if self._rate > in_rate + 1e-6:
            raise err.InvalidValue(f"a tap's rate is at most the radio's: {self._rate:,.0f} S/s of {in_rate:,.0f}")
        limit = settings.native.OFFSET_USABLE * in_rate - self._rate / 2
        if abs(self._offset) > max(limit, 0.0) + 1e-6:
            raise err.InvalidValue(f"a tap at {self._offset:,.0f} Hz and {self._rate:,.0f} S/s doesn't fit the {in_rate:,.0f} S/s "
                                   f"stream: its centre is at most {max(limit, 0.0):,.0f} Hz from the radio's")
        capacity = max(int(self._buffer * self._rate), self._host.queue_floor(self._rate), 1)
        slot = self._host.slot(self._channel)
        if self._id is None:
            self._id = sdr.device.add_rx_tap(slot, in_rate, self._rate, self._offset, pass_, atten, capacity)
        else:
            sdr.device.retarget_rx_tap(self._id, in_rate, self._rate, pass_, atten)
        self._in_rate = in_rate
        self._lost = 0

    @property
    def waiting(self) -> bool:
        """True while the tap doesn't fit the radio's rate (it gives nothing, and is made again when a rate fits it)"""
        return self._id is None and self._lost is None

    def retarget(self):
        """The radio's rate changed (it calls this)"""
        if self._id is None and self._lost is not None:   # (closed: a tap that no longer fit, `_lost` None, is made again)
            return
        try:
            self._make()
        except (err.Error, ValueError) as exc:
            warn.InvalidValue(f"{type(self._sdr).NAME}: a tap at {self._offset:,.0f} Hz can't follow the radio's new rate "
                              f"({exc}): it gives nothing until it fits again")
            self._sdr.device.remove_rx_tap(self._id)
            self._id = None
            self._lost = None   # (not closed: a rate that fits again makes it)

    # --- reading --- #
    @property
    def rate(self) -> float:
        """The tap's sample rate [Hz]"""
        return self._rate

    @property
    def offset_limit(self) -> float:
        """The most the tap's offset may be [Hz]: what fits the radio's stream beside the tap's own band"""
        return max(settings.native.OFFSET_USABLE * self._in_rate - self._rate / 2, 0.0)

    @property
    def offset(self) -> float:
        """Where the tap is centred, from the frequency the radio is tuned to [Hz]. Settable: at once, with no gap"""
        return self._offset
    @offset.setter
    def offset(self, hz):
        hz = float(hz)
        if not math.isfinite(hz):
            raise err.InvalidValue(f"the offset is a frequency in Hz, not {hz:g}")
        limit = self.offset_limit
        if abs(hz) > limit + 1e-6:
            raise err.InvalidValue(f"offset {hz:,.0f} Hz is more than this tap can be from the radio's centre, ±{limit:,.0f}")
        self._live()
        self._sdr.device.set_rx_tap_offset(self._id, hz)
        self._offset = hz

    @property
    def freq(self) -> float:
        """The tap's centre frequency [Hz]: the radio's (the stream's own offset taken off) and the tap's offset"""
        return self._sdr.get_rx_freq(self._channel) - self._sdr.get_rx_offset(self._channel) + self._offset

    def _live(self):
        if self._id is None:
            raise err.InvalidValue("this tap is closed" if self._lost is not None else "this tap doesn't fit the radio's rate now")
        if not self._sdr.state["open"]:
            raise err.NotOpen("the radio is closed")

    def read(self, count, timeout=None):
        """Exactly `count` samples (complex64), waiting up to `timeout` seconds for them (None: for ever): `err.Timeout`
        if they don't come. Samples the radio's stream lost are not marked (see `stats`): the tap runs on"""
        import time
        self._live()
        if int(count) < 0:
            raise err.InvalidValue(f"can't read {int(count)} samples")
        out = np.empty(int(count), np.complex64)
        got = 0
        end = None if timeout is None else time.monotonic() + timeout
        while got < len(out):
            left = -1.0 if end is None else max(end - time.monotonic(), 0.0)
            part, _ = self._sdr.device.read_rx_tap(self._id, len(out) - got, min(left, 0.25) if left >= 0 else 0.25)
            out[got:got + len(part)] = part
            got += len(part)
            if got < len(out) and end is not None and time.monotonic() >= end:
                raise err.Timeout(f"tap: {got} of {len(out)} samples in {timeout} s")
            self._live()
        return out

    def read_block(self, count, timeout):
        """(samples, index): up to `count` samples, waiting up to `timeout` seconds for that many, and the tap's stream index
        of the first; an index past the end of the last block is samples lost in between. A server's bridge reads this way"""
        self._live()
        return self._sdr.device.read_rx_tap(self._id, int(count), float(timeout))

    def get_samples(self):
        """Whatever has arrived (complex64)"""
        self._live()
        return self._sdr.device.read_rx_tap(self._id, 1 << 30, 0.0)[0]

    def flush(self):
        """Discard what is queued; returns how many samples"""
        self._live()
        return self._sdr.device.flush_rx_tap(self._id)

    @property
    def stats(self) -> dict:
        """The queue's counts: samples (delivered), total (the stream's index), dropped (lost to a full queue), skipped
        (lost before it: the radio's overflows), pending (queued now)"""
        self._live()
        return self._sdr.device.rx_tap_stats(self._id)

    def close(self):
        """End the tap (the radio goes on)"""
        if self._id is not None and self._sdr.state["open"]:
            self._sdr.device.remove_rx_tap(self._id)
        self._id, self._lost = None, 0
        self._host.forget(self)

    def __enter__(self):
        return self
    def __exit__(self, *exc):
        self.close()


class TapDevice(NativeDevice):
    """A tap as a device of its own, for a server to host (`pysdrlib.remote`): reads and `RxMeta`, a `set_rx_offset` that moves
    the tap, and clients that attach to it like any radio. Its rate is the tap's; its frequency is the radio's plus the
    tap's offset, and follows the radio's tuning, with an `Event`. It carries the samples when the radio streams"""
    OWN_EXTENSION = False
    DDC = False   # (the tap has it: this device's own rates are the tap's)
    NAME = "Tap"
    CLIENT_OPEN_ARGS = ()
    CAPS = Capabilities(
        driver="",
        freq=[Range(0, 1e12)], default_freq=100_000_000,
        rates=[Range(1, 1e10)], default_rate=200_000,
        gains={"rx": {}, "tx": {}},
    )
    CAN_TRANSMIT = False
    STALL_TIMEOUT = None          # the radio's stream may not be running: that isn't a stalled tap
    SAMPLE_FORMAT = convert.FLOAT32
    POLL_SECONDS = 0.05           # how long the tap is waited on for samples, and how often its frequency is looked at
    BLOCK_SAMPLES = 65536

    def __init__(self, tap):
        super().__init__()
        self._tap = tap
        self._thread = None
        self._stop = threading.Event()
        self._ended = None

    def _open(self):
        self._assume(freq=float(self._tap.freq), rate=float(self._tap.rate))
        self._rx_offset = float(self._tap.offset)   # (the tap's: `get_rx_freq` is the radio's and this)
        dev = _samples.NullDevice()
        fmt = self.SAMPLE_FORMAT
        dev.set_format(fmt.kind, fmt.bits, fmt.storage, fmt.packed)
        self.device = dev
        self._rate_changed()
        return dev

    def _capabilities(self, caps):
        caps.rates, caps.default_rate = [Range(self._tap.rate, self._tap.rate)], self._tap.rate
        caps.channels = {"rx": 1, "tx": 0}
        return caps

    def _close(self):
        if self.state["rx"]:
            self.stop_rx()
        self._tap.close()
        self.device.close()

    def _rx_lost(self):
        return self._ended

    def _rx_offset_limit(self):
        return self._tap.offset_limit

    def _set_rx_shift(self, hz):
        self._tap.offset = hz   # (the radio's tuning is the radio's: the offset is the tap's own)

    def _set_rx_freq(self, freq, channel=0):
        pass   # the radio's, and the offset's

    def _set_rx_sample_rate(self, rate, channel=0):
        self._watchdog.set_rate(self._rx_rate)

    def _set_rx_gain(self, gain, channel=0):
        pass

    def _set_rx_channels(self, channels):
        pass

    def _run(self):
        expect = None   # the tap's index the next sample should have
        checked = time.monotonic()
        buf_size = self.BLOCK_SAMPLES
        while not self._stop.is_set():
            if self._tap.waiting:   # not fitting the radio's rate for now: it comes back with a rate that does
                self._stop.wait(self.POLL_SECONDS)
                continue
            try:
                block, first = self._tap.read_block(buf_size, self.POLL_SECONDS)
            except (err.Error, ValueError) as exc:   # closed, or no longer fits the radio's rate
                self._ended = f"the tap ended: {exc}"
                return
            if len(block):
                if expect is not None and first > expect:
                    self.device.skip_rx(first - expect, 0)
                self.device.dispatch_rx(np.ascontiguousarray(block).view(np.float32), None, 0)
                expect = first + len(block)
                continue
            now = time.monotonic()
            if now - checked >= self.POLL_SECONDS:   # (the radio retuned: the tap is centred elsewhere over the air)
                checked = now
                freq = float(self._tap.freq)
                if abs(freq - self._now_freq) > 0.5:
                    self._tune_freq(freq, "rx", 0, False)

    def _start_rx(self):
        super()._start_rx()
        self._stream_starts_at(0, freq=self._rx_freq, rate=self._rx_rate)
        self._ended = None
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="pysdrlib-tap", daemon=True)
        self._thread.start()

    def _stop_rx(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        super()._stop_rx()
