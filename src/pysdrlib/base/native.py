"""`NativeDevice`: the base of every driver over a compiled extension.

The extension streams on its own thread, converting to complex64 and queueing in C++ without the GIL. This class adds
the Python side: draining the queue, the stall watchdog, drop reporting (`on_drop`, `stats`) and transmit through the
extension's queue. A driver subclasses it and implements only what is particular to its hardware: see
`pysdrlib.contributing`.
"""
import contextlib

import numpy as np

from .. import err, warn
from .device import Device
from .watchdog import StreamStats, Watchdog

class NativeDevice(Device):
    """A Device driven by a compiled extension (pybind11, see `csrc/pysdrlib_native/include/hardware_pybind.hpp`).

    The extension's device object, `self.device`, streams on a thread of its own. That thread converts the
    raw samples to complex64 (with the device's sample format) and queues them, all in C++ and without the
    GIL, so a busy Python thread (a GUI redraw, say) cannot hold up the driver and overflow the hardware's
    buffers. `get_samples` drains the queue. A device only implements what is particular to its hardware:
    `_open`, tuning and gain.

        class MyDevice(NativeDevice):
            SAMPLE_FORMAT = convert.INT8
            def _open(self): return lib.mydev.open()
            def _set_rx_freq(self, freq, channel=0): self.device.set_freq(int(freq))

    Receiving is watched (see `Watchdog`), each time `get_samples` or `read` looks at the queue:
    - the device stops delivering for `stall_timeout` seconds: raises `err.StreamStalled`, once any
      samples still buffered have been returned
    - samples were dropped, by the device or because they were not read in time: what `on_drop` says
      ("warn": `warn.Dropped`, "raise": `err.Dropped`, "ignore", or a function called with the count and a message)
    `stats` has the counts; `read(..., meta=True)` says where in the stream they were lost.
    """
    OWN_EXTENSION = True   # streams through an extension of its package's (False: pysdrlib's hardware-less NullDevice)
    BUFFER_SECONDS = 0.5   # how much stream `get_samples` may fall behind by before dropping the oldest
    MAX_BUFFER_SAMPLES = None   # caps that queue, for a device whose declared rate can be anything (None: no cap)
    STALL_TIMEOUT = 1.0    # seconds without samples before the stream is considered stalled; None: never
    TX_BUFFER_SECONDS = 0.25   # how much stream `write` may queue ahead of the radio before it blocks

    def __init__(self):
        super().__init__()
        self._watchdog = Watchdog(type(self).STALL_TIMEOUT)
        self._dropped_reported = 0
        self.on_drop = "warn"
        self._rx_base = 0          # stream index of the queue's sample 0 (the queue restarts when the rate changes)
        self._read_at = {}         # slot -> (`_rx_position`) as the last read of it left it, for its RxMeta

    @property
    def stall_timeout(self):
        """Seconds without samples before `get_samples` raises `err.StreamStalled`; None disables"""
        return self._watchdog.stall_timeout
    @stall_timeout.setter
    def stall_timeout(self, seconds):
        self._watchdog.stall_timeout = seconds

    @property
    def stats(self) -> StreamStats:
        """Samples delivered, dropped and missing, and stalls, since `start_rx`"""
        native = self.device.rx_stats()
        self._watchdog.observe(native["samples"], native["age"], native["max_chunk"])
        return self._watchdog.stats(native["dropped"])

    def _rate_changed(self, rate=None):
        """Size the queue, and judge the stream, for a new sample rate; call when it changes. rate: the one the hardware
        chose, where it isn't the one being set (`_rx_rate`)"""
        rate = self._rx_rate if rate is None else rate
        size = int(type(self).BUFFER_SECONDS * rate)
        if type(self).MAX_BUFFER_SAMPLES is not None:
            size = min(size, type(self).MAX_BUFFER_SAMPLES)
        reached = self.device.set_rx_buffer(size, len(self._rx_channels))   # a queue per channel
        if self._state["rx"]:   # resizing the queue discards it and restarts its count: keep the stream's indices going
            self._rx_base += reached
            self._read_at.clear()
            self._rxstate.discard_before(self._rx_base)
            # (the driver's thread stamps the new queue; until then, or if it doesn't, `hw_time` is None)
            self._rxstate.forget_stamps()
        self._dropped_reported = 0
        self._watchdog.set_rate(rate)

    @contextlib.contextmanager
    def _reconfiguring(self):
        """Around a change that interrupts the receive stream for a while (a restart in the vendor library, a new
        clock): the gap is not a stall or a shortfall, and the stream is judged from what arrives after it"""
        self._watchdog.hold()
        try:
            yield
        finally:
            self._watchdog.release()

    def _close(self):
        self.device.close()

    def _rx_failed(self):
        """Why the receive stream ended on an error while the device is still there (the driver's thread gave up), or None.
        A driver that can tell overrides it: once nothing is left to read, `read` raises err.StreamStalled with the reason,
        without waiting for `stall_timeout`"""
        return None

    def _start_rx(self):
        self._rx_base = 0
        self._read_at.clear()
        self._rate_changed()
        self.device.reset_rx_stats()
        self._watchdog.start(self._rx_rate)   # before the device starts, so its startup counts
        self.device.start_rx()
    def _stop_rx(self):
        self._watchdog.stop()
        self.device.stop_rx()

    def _get_samples(self):
        samples = self.device.read_rx()
        self._check_stream(have_samples=len(samples) > 0)
        return samples

    def _rx_take_all(self):
        # (all that is queued up to a gap, as `_get_samples`, with its place in the stream)
        return self._rx_read(self.device.wait_rx(0, 0.0, 0))

    # --- the generic read path (Device.read) on the native queue --- #
    # slot: the k-th of rx_channels (all queues are fed together, so their indices line up)
    def _rx_wait(self, count, timeout, slot=0):
        ready = self.device.wait_rx(int(count), float(timeout), slot)
        self._check_stream(have_samples=ready > 0)
        return ready
    def _rx_read(self, count, slot=0):
        out = np.empty(int(count), dtype=np.complex64)
        n, first = self._rx_read_into(out, 0.0, slot)
        return out[:n], first
    def _rx_read_into(self, out, timeout, slot=0):
        # one native call: wait, read straight into `out`, and the counters the watchdog needs
        n, first, stamps, *counters = self.device.read_rx_into(out, float(timeout), slot)
        self._read_at[slot] = self._position_of(counters)
        if slot:   # the stream is judged by its first queue (all are fed together)
            counters = self.device.rx_counters()
        self._check_counters(*counters, have_samples=n > 0)
        if n and stamps:
            self._take_stamp(slot)
        return n, self._rx_base + first

    def _position_of(self, counters):
        """`_rx_position` from a slot's counters (`rx_counters`, or `read_rx_into`'s)"""
        _, total, _, _, age = counters
        return self._rx_base + total, None if age < 0 else age
    def _read_position(self, slot):
        at = self._read_at.pop(slot, None)   # (where the read just made left the stream: no need to ask again)
        return at if at is not None else self._rx_position(slot)

    def _take_stamp(self, slot):
        """The driver's hardware timestamps (`stamp_rx`) go into the stream's state, so they reach RxMeta.hw_time here,
        and the clients of a server"""
        for index, t in self.device.take_rx_stamps(slot):
            index += self._rx_base
            self._rxstate.stamp(index, t, self._rx_channels[slot])
    def _rx_position(self, slot=0):
        return self._position_of(self.device.rx_counters(slot))
    def _rx_flush(self, slot=0):
        return self.device.flush_rx(slot)   # all of it: a `read_rx` stops at a gap

    # --- transmitting (Device.write) on the native transmit queues, one per channel of the stream --- #
    # The extension's transmit thread (or callback) encodes complex64 to the hardware's format without the GIL
    def _start_tx(self):
        self.device.set_tx_buffer(int(self.TX_BUFFER_SECONDS * (self.get_tx_sample_rate(self.tx_channels[0]) or self._rx_rate)))
        self.device.start_tx()
    def _stop_tx(self):
        self.device.stop_tx()
    def _tx_write(self, samples, timeout, slot=0):
        return self.device.write_tx(samples, timeout, slot)
    def _tx_check(self):
        tx_error = self.device.tx_error()
        if tx_error:
            raise err.StreamStalled(f"{type(self).NAME} stopped transmitting: {tx_error}")
    def _tx_stats(self, slot=0):
        return self.device.tx_stats(slot)

    @property
    def tx_stats(self):
        """{"written", "sent", "underruns", "pending", "async_errors"} samples counted since start_tx, for the first
        transmit channel (`get_tx_stats(channel)` for others). underruns: samples of silence sent because `write` was
        not keeping up"""
        return self._tx_stats(0)

    def _report_drop(self, count, message):
        policy = self.on_drop
        if callable(policy):
            policy(count, message)
        elif policy == "raise":
            raise err.Dropped(message)
        elif policy == "warn":
            warn.Dropped(message)
        elif policy != "ignore":
            raise ValueError(f"on_drop is 'warn', 'raise', 'ignore' or a function, not {policy!r}")

    def _check_stream(self, have_samples):
        self._check_counters(*self.device.rx_counters(), have_samples=have_samples)

    def _check_counters(self, samples, total, dropped, max_chunk, age, have_samples):
        """Judge the stream by the extension's counters (`rx_counters`): report drops and shortfalls, raise on a stall"""
        report = self._watchdog.check(samples, None if age < 0 else age, max_chunk)
        if dropped > self._dropped_reported:
            count, self._dropped_reported = dropped - self._dropped_reported, dropped
            self._report_drop(count, f"{type(self).NAME}: {count:,} samples dropped because they were not read "
                                     f"within {type(self).BUFFER_SECONDS}s")
        if report.shortfall_start:   # once per episode; stats.missing keeps the total
            self._report_drop(report.missing, f"{type(self).NAME}: delivering fewer samples than {self._rx_rate:,.0f} "
                                              f"samples/s requires (about {report.missing:,} missing in the last window)")
        if not have_samples:
            why = self._rx_lost()
            if why:
                raise err.Lost(f"{type(self).NAME}: {why}")
            failed = self._rx_failed()
            if failed:
                raise err.StreamStalled(f"{type(self).NAME} stopped receiving: {failed}. Call stop_rx() and start_rx() "
                                        "to restart it; if that does not help, close and reopen the device.")
        if report.stalled and not have_samples:
            stats = self.stats
            raise err.StreamStalled(
                f"{type(self).NAME} stopped delivering samples {stats.age:.1f}s ago ({stats.samples:,} received "
                "since start_rx). Call stop_rx() and start_rx() to restart it; if that does not help, close and "
                "reopen the device.")

class MultiChannelNativeDevice(NativeDevice):
    """A `NativeDevice` with several channels each way, over an extension whose device runs the streaming threads
    itself (C++ `ThreadedDevice`): it offers `num_rx_channels`/`num_tx_channels`, `set_rx_channels`/
    `set_tx_channels`, `set_rx_bandwidth`/`set_tx_bandwidth` (which return the bandwidth chosen) and `rx_error`.
    """

    def _channels(self, direction):
        return range(self.device.num_rx_channels() if direction == "rx" else self.device.num_tx_channels())

    def _rx_failed(self):
        """What ended the receive thread, if an error did"""
        if self.device is None or not self._state["rx"]:
            return None
        return self.device.rx_error() or None

    def _set_bandwidth(self, direction, bandwidth, channel=0):
        if direction == "rx":
            return self.device.set_rx_bandwidth(float(bandwidth), channel)
        return self.device.set_tx_bandwidth(float(bandwidth), channel)

    # --- which channels stream --- #
    def _set_rx_channels(self, channels):
        self.device.set_rx_channels(list(channels))
    def _set_tx_channels(self, channels):
        self.device.set_tx_channels(list(channels))
