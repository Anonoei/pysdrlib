"""The transmit-to-receive latency measurements: a burst sent on one path and found on the other"""
import math
import time

import numpy as np

from .. import err
from . import settings


class _Loopback:
    """A known burst, and finding it in what the receiver read: `measure_tx_rx_latency`'s and `measure_tx_start_latency`'s"""
    def __init__(self, dev, burst_seconds):
        self.dev = dev
        self.rx, self.tx = dev.rx_channels[0], dev.tx_channels[0]
        self.rate = rate = dev.get_rx_sample_rate(self.rx)
        if abs(dev.get_tx_sample_rate(self.tx) - rate) > 1e-6 * rate:
            dev.set_tx_sample_rate(rate, self.tx)
        n = max(256, int(round(float(burst_seconds) * rate)))
        rng = np.random.default_rng(1)
        amplitude = settings.latency.BURST_AMPLITUDE
        self.burst = (amplitude * (rng.choice([-1.0, 1.0], n) + 1j * rng.choice([-1.0, 1.0], n))).astype(np.complex64)
        self.count = int(round((settings.latency.TX_AFTER + settings.latency.TRAIL) * rate)) + n
        self.size = 1 << int(self.count + n - 1).bit_length()
        self.reference = np.conj(np.fft.fft(self.burst, self.size))
        self.ratios = []

    def run(self, timeout, tx_at, host=False):
        """Receive from a second ahead, transmit the burst (`tx_at` is what `start_tx(at=)` takes: the radio's clock, or the
        computer's with `host`), and the radio's time of the burst's first sample as received"""
        dev, rate, count = self.dev, self.rate, self.count
        dev.start_rx(at=dev.get_time() + settings.latency.RX_AHEAD)
        try:
            at = tx_at()
            dev.start_tx(at=at)
            x = meta = None
            try:
                dev.write(self.burst, timeout=timeout)
                if host:   # (the queue is held until `at`: read meanwhile, and a drain after it isn't a stall)
                    x, meta = dev.read(count, timeout=timeout, meta=True)
                dev.stop_tx(drain=True)
            except BaseException:
                if dev.state["tx"]:
                    dev.stop_tx()
                raise
            if meta is None:
                x, meta = dev.read(count, timeout=timeout, meta=True)
        finally:
            dev.stop_rx()
        if meta.hw_time is None:
            raise err.NotSupported(f"{type(dev).NAME} gives no time of its clock with its samples (RxMeta.hw_time)")
        if meta.gaps:
            raise err.Dropped(f"{sum(g[1] for g in meta.gaps):,} samples were lost during the measurement: run it again")
        magnitude = np.abs(np.fft.ifft(np.fft.fft(x, self.size) * self.reference))[:count]
        k = int(np.argmax(magnitude))
        floor = float(np.median(magnitude))
        ratio = float(magnitude[k]) / floor if floor > 0 else float("inf")
        if not ratio >= settings.latency.PEAK_RATIO:
            raise err.NotSupported(f"the burst wasn't found in what was received (its correlation stands {ratio:.1f} times above the "
                                   f"median, {settings.latency.PEAK_RATIO:g} needed): connect the transmitter to the receiver, "
                                   f"or raise the transmit gain or the receive gain")
        shift = 0.0
        if 0 < k < count - 1:   # (the peak's place between two samples)
            a, b, c = float(magnitude[k - 1]), float(magnitude[k]), float(magnitude[k + 1])
            if a - 2 * b + c:
                shift = 0.5 * (a - c) / (a - 2 * b + c)
        self.ratios.append(ratio)
        return meta.hw_time + (k + shift) / rate

    @property
    def peak_db(self):
        return 20 * math.log10(min(self.ratios))


def _need_loopback(dev):
    caps = dev.caps
    if not (caps.timed_tx and caps.timed_start and caps.full_duplex):
        raise err.NotSupported(f"{type(dev).NAME} can't transmit and receive at once on one clock (caps.timed_tx, timed_start, full_duplex)")
    if dev.state["rx"] or dev.state["tx"]:
        raise err.Busy("stop receiving and transmitting first: the measurement runs its own streams")


def measure_tx_rx_latency(dev, burst_seconds, repeat, timeout):
    """`Device.measure_tx_rx_latency`: a known burst transmitted at a time of the radio's clock and found in what it receives, `repeat`
    times; the time from one to the other, with how far the runs differ"""
    _need_loopback(dev)
    loop = _Loopback(dev, burst_seconds)
    found = []
    for _ in range(int(repeat)):
        start_tx = None

        def at():
            nonlocal start_tx
            start_tx = dev.get_time() + settings.latency.RX_AHEAD + settings.latency.TX_AFTER
            return start_tx
        found.append(loop.run(timeout, at) - (start_tx or 0.0))
    seconds = float(np.median(found))
    dev.caps.tx_rx_latency, dev.caps.tx_rx_latency_measured = seconds, True
    rate = loop.rate
    return {"seconds": seconds, "samples": seconds * rate, "rate": float(rate), "spread": float(max(found) - min(found)),
            "runs": [float(f) for f in found], "peak_db": loop.peak_db, "freq": dev.get_rx_freq(loop.rx)}


def _clock_offset(dev, rounds=15):
    """(the radio's clock less the computer's, how far that may be out): the radio read between two readings of the
    computer's, the quickest of `rounds`"""
    best = None
    for _ in range(rounds):
        before = time.time()
        device = dev.get_time()
        after = time.time()
        if best is None or after - before < best[1]:
            best = (device - (before + after) / 2, after - before)
    return best[0], best[1] / 2


def measure_tx_start_latency(dev, burst_seconds, repeat, timeout):
    """`Device.measure_tx_start_latency`: starts by the computer's clock, as a radio with none starts them, on a radio that has
    a clock to see where the burst went out; the lead the transmit start needs to be at the time asked"""
    _need_loopback(dev)
    if dev.tx_start_latency is None:
        raise err.NotSupported(f"{type(dev).NAME} starts by the computer's clock in the radio itself: nothing to measure")
    caps = dev.caps
    if not caps.tx_rx_latency_measured:
        measure_tx_rx_latency(dev, burst_seconds, 1, timeout)   # (the radio's own transmit-to-receive time comes out of it)
    loop = _Loopback(dev, burst_seconds)
    offset, clock_error = _clock_offset(dev)
    lead = dev.tx_start_latency
    errors = []
    with dev.host_clock_starts():
        for _ in range(int(repeat)):
            asked = None

            def at():
                nonlocal asked
                asked = time.time() + settings.latency.RX_AHEAD + settings.latency.TX_AFTER
                return asked
            onset = loop.run(timeout, at, host=True)
            errors.append((onset - offset) - caps.tx_rx_latency - asked)   # (late: positive)
    error = float(np.median(errors))
    dev.set_start_latency(tx=lead + error)
    return {"seconds": lead + error, "error": error, "spread": float(max(errors) - min(errors)),
            "runs": [float(e) for e in errors], "clock_error": clock_error, "peak_db": loop.peak_db,
            "rate": float(loop.rate), "freq": dev.get_rx_freq(loop.rx)}
