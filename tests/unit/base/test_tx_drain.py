"""`stop_tx(drain=True)` waits for what was written to be transmitted; without it, what is queued is dropped"""
import threading
import time

import numpy as np
import pytest

import pysdrlib
from pysdrlib import err


class _Queued(pysdrlib.device("sim").__class__):
    """A sim whose transmit queue empties by the clock, as a radio's does"""
    left = 0
    moving = True

    def _tx_write(self, samples, timeout, slot=0):
        self.written = getattr(self, "written", 0) + len(samples)
        self.since, self.left = time.monotonic(), self.pending() + len(samples)
        return len(samples)

    def pending(self):
        if not self.moving or not self.left:
            return self.left
        return max(0, self.left - int((time.monotonic() - self.since) * self.get_tx_sample_rate()))

    def _tx_stats(self, slot=0):
        return {"written": getattr(self, "written", 0), "pending": self.pending()}

    def _stop_tx(self):
        self.unsent = self.pending()


@pytest.fixture
def sdr():
    sdr = _Queued(transmit=True)
    sdr.open()
    sdr.set_tx_sample_rate(1e6)
    sdr.start_tx()
    yield sdr
    sdr.close()


def test_stop_tx_drops_what_is_queued(sdr):
    sdr.write(np.zeros(500_000, np.complex64))
    began = time.monotonic()
    sdr.stop_tx()
    assert time.monotonic() - began < 0.1 and sdr.unsent > 300_000


def test_drain_waits_for_it(sdr):
    sdr.write(np.zeros(200_000, np.complex64))
    began = time.monotonic()
    sdr.stop_tx(drain=True)
    assert sdr.unsent == 0 and time.monotonic() - began >= 0.19 and not sdr.state["tx"]


def test_drain_waits_for_what_is_past_the_queue(sdr):
    sdr.TX_IN_FLIGHT = 100_000
    sdr.write(np.zeros(100_000, np.complex64))
    began = time.monotonic()
    sdr.stop_tx(drain=True)
    assert time.monotonic() - began >= 0.19


def test_drain_of_a_radio_that_stopped_taking_samples(sdr):
    sdr.moving = False
    sdr.stall_timeout = 0.1
    sdr.write(np.zeros(1000, np.complex64))
    with pytest.raises(err.StreamStalled):
        sdr.stop_tx(drain=True)
    assert not sdr.state["tx"]


def test_a_write_under_way_ends_as_the_drain_begins(sdr):
    wrote = []
    sdr._tx_write = lambda samples, timeout, slot=0: time.sleep(timeout) or 0   # a full queue
    thread = threading.Thread(target=lambda: wrote.append(sdr.write(np.zeros(100, np.complex64))))
    thread.start()
    time.sleep(0.05)
    sdr.stop_tx(drain=True)
    thread.join(2)
    assert wrote == [0]


def test_a_change_after_queued_waits_for_what_was_written(sdr):
    sdr.write(np.zeros(200_000, np.complex64))
    began = time.monotonic()
    sdr.set_tx_freq(100e6, after_queued=True)
    assert time.monotonic() - began >= 0.19 and sdr.pending() == 0 and sdr.state["tx"]


def test_a_change_without_it_does_not_wait(sdr):
    sdr.write(np.zeros(200_000, np.complex64))
    began = time.monotonic()
    sdr.set_tx_freq(100e6)
    sdr.set_tx_gain(0.5)
    assert time.monotonic() - began < 0.1


def test_after_queued_with_nothing_transmitting_does_not_wait():
    sdr = _Queued(transmit=True)
    sdr.open()
    try:
        sdr.set_tx_sample_rate(1e6)
        sdr.set_tx_freq(100e6, after_queued=True)
        sdr.set_tx_gain(0.5, after_queued=True)
    finally:
        sdr.close()


def test_a_transmit_stage_takes_after_queued_and_a_receive_stage_does_not():
    import inspect

    from support.devices import BY_NAME
    hackrf = BY_NAME["hackrf"].device_class
    assert "after_queued" in inspect.signature(hackrf.set_tx_if_gain).parameters
    assert "after_queued" not in inspect.signature(hackrf.set_rx_if_gain).parameters


def test_every_transmitter_declares_the_same_three_delays(sdr):
    p = sdr.tx_pipeline()
    assert set(p) == {"queue", "in_flight", "tail", "total"}
    assert p["total"] == pytest.approx(p["queue"] + p["in_flight"] + p["tail"])
    assert p["queue"] == type(sdr).TX_BUFFER_SECONDS


@pytest.mark.parametrize("driver", ["hackrf", "bladerf", "uhd"])
def test_a_hardware_transmitter_says_what_its_pipeline_holds(driver):
    """The in-flight samples and tail of a radio that transmits are declared (zero would make `stop_tx(drain=True)` return
    with the last of a burst still on its way), and are in the same units on each"""
    from support.devices import BY_NAME
    cls = BY_NAME[driver].device_class
    assert cls.CAN_TRANSMIT and cls.TX_IN_FLIGHT > 0 and 0 < cls.TX_TAIL_SECONDS < 1.0
    assert 0 < cls.TX_BUFFER_SECONDS <= 1.0
