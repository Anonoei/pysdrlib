"""A tap on a receive stream: another channel from the same radio, with its own centre and rate

One radio, several signals at once: each tap is a DDC of its own on the stream the hardware delivers (before the
stream's own rate is made), into a queue of its own. It needs `NativeDevice`'s software DDC (not a radio whose DDC is
its own, as the RX-888's, nor a remote one).

    with sdr.open_rx_tap(offset=-1.2e6, rate=200e3) as fm:     # 1.2 MHz below the radio's tuned frequency
        air = sdr.open_rx_tap(offset=+2.5e6, rate=25e3)
        sdr.start_rx()
        x = fm.read(200_000, timeout=2)                        # complex64, `fm.rate` samples a second
        y = air.read(25_000, timeout=2)

The radio's rate must hold both, with room at the edges (`sdr.get_rx_sample_rate()`, and the DDC's source when it makes
it). A tap follows the radio's tuning (`tap.freq` is the radio's plus its offset), and a change of the radio's rate
makes it again, discarding what it had queued.
"""
import math

import numpy as np

from .. import err, warn
from . import settings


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
        capacity = max(int(self._buffer * self._rate), 1)
        slot = self._host.slot(self._channel)
        if self._id is None:
            self._id = sdr.device.add_rx_tap(slot, in_rate, self._rate, self._offset, pass_, atten, capacity)
        else:
            sdr.device.retarget_rx_tap(self._id, in_rate, self._rate, pass_, atten)
        self._in_rate = in_rate

    def retarget(self):
        """The radio's rate changed (it calls this)"""
        if self._id is None:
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
    def offset(self) -> float:
        """Where the tap is centred, from the frequency the radio is tuned to [Hz]. Settable: at once, with no gap"""
        return self._offset
    @offset.setter
    def offset(self, hz):
        hz = float(hz)
        limit = max(settings.native.OFFSET_USABLE * self._in_rate - self._rate / 2, 0.0)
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
        out = np.empty(int(count), np.complex64)
        got = 0
        end = None if timeout is None else time.monotonic() + timeout
        while got < len(out):
            left = -1.0 if end is None else max(end - time.monotonic(), 0.0)
            part = self._sdr.device.read_rx_tap(self._id, len(out) - got, min(left, 0.25) if left >= 0 else 0.25)
            out[got:got + len(part)] = part
            got += len(part)
            if got < len(out) and end is not None and time.monotonic() >= end:
                raise err.Timeout(f"tap: {got} of {len(out)} samples in {timeout} s")
            self._live()
        return out

    def get_samples(self):
        """Whatever has arrived (complex64)"""
        self._live()
        return self._sdr.device.read_rx_tap(self._id, 1 << 30, 0.0)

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
