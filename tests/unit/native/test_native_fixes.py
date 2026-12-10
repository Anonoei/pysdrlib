"""Regressions of the native receive path and its Python side (`base/native.py`), on the real `_samples` extension
(NullDevice, the simulator and the shared-memory ring). The UHD driver's C++ is in test_uhd_native.py.
"""
import subprocess
import sys
import threading
import time

import numpy as np
import pytest

import pysdrlib
from pysdrlib import err
from pysdrlib.base.lib import samples as _samples

from support.devices import BY_NAME, fake_lib

BLOCK = np.zeros(2000, np.int8)   # 1000 samples


def two_slots():
    dev = _samples.NullDevice()
    dev.set_rx_buffer(100_000, 2)
    return dev


class TestResizingSeveralQueues:
    def test_a_resize_between_the_slots_of_a_delivery_keeps_them_aligned(self):
        dev = two_slots()
        dev.dispatch_rx(BLOCK, None, 0)
        dev.set_rx_buffer(200_000, 2)
        dev.dispatch_rx(BLOCK, None, 1)   # the rest of a delivery whose start was discarded
        for slot in (0, 1):
            dev.dispatch_rx(BLOCK, None, slot)
        assert [dev.rx_counters(slot)[1] for slot in (0, 1)] == [1000, 1000]

    def test_losses_and_stamps_wait_for_the_first_slot_too(self):
        dev = two_slots()
        dev.skip_rx(10, 0)
        dev.set_rx_buffer(200_000, 2)
        dev.skip_rx(10, 1)
        dev.stamp_rx(1.0, 1)
        assert dev.rx_counters(1)[1] == 0 and not dev.take_rx_stamps(1)

    def test_while_a_thread_delivers(self):
        for _ in range(40):
            dev, stop = two_slots(), threading.Event()

            def deliver():
                while not stop.is_set():
                    for slot in (0, 1):
                        dev.dispatch_rx(BLOCK, None, slot)
            thread = threading.Thread(target=deliver)
            thread.start()
            time.sleep(0.001)
            dev.set_rx_buffer(200_000, 2)
            time.sleep(0.001)
            stop.set()
            thread.join()
            assert dev.rx_counters(0)[1] == dev.rx_counters(1)[1]

    def test_returns_how_far_the_stream_had_got(self):
        dev = _samples.NullDevice()
        assert dev.set_rx_buffer(100_000) == 0
        dev.dispatch_rx(BLOCK)
        dev.skip_rx(5)
        assert dev.set_rx_buffer(100_000) == 1005


@pytest.fixture
def stalled_sim():
    """A receiving sim whose thread delivers nothing: the test feeds the queue itself"""
    sdr = pysdrlib.device("sim")
    sdr.open()
    sdr.on_drop = "ignore"
    sdr.stall_timeout = None
    sdr.initialize(rate=1e6)
    sdr.stall()
    sdr.start_rx()
    time.sleep(0.05)
    sdr.flush()
    yield sdr
    sdr.close()


def test_flush_discards_what_is_queued_past_a_gap(stalled_sim):
    sdr = stalled_sim
    sdr.device.dispatch_rx(BLOCK)
    sdr.device.skip_rx(500)
    sdr.device.dispatch_rx(BLOCK)
    assert sdr.flush() == 2000
    samples, index = sdr.read_available()
    assert not len(samples)
    sdr.device.dispatch_rx(BLOCK)
    assert sdr.read_available()[1] == index   # where the stream is now


def test_hw_time_follows_a_rate_change():
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(rate=1e6)
        sdr.start_rx()
        sdr.read(700_000, timeout=5)
        before = sdr.read(100_000, timeout=5, meta=True)[1]
        sdr.set_rx_sample_rate(20e6, flush=True)
        after = sdr.read(10_000, timeout=5, meta=True)[1]
        assert after.hw_time is not None and after.hw_time > before.hw_time
        assert abs(after.hw_time - time.time()) < 0.25


def test_a_stamp_from_before_a_rate_change_is_not_extrapolated(stalled_sim):
    sdr = stalled_sim
    sdr.device.stamp_rx(100.0)
    sdr.device.dispatch_rx(BLOCK)
    assert sdr.read(500, timeout=1, meta=True)[1].hw_time is not None
    sdr.set_rx_sample_rate(2e6)
    sdr.device.dispatch_rx(BLOCK)   # a driver that doesn't stamp the new queue
    assert sdr.read(500, timeout=1, meta=True)[1].hw_time is None


@pytest.mark.parametrize("timeout", [float("inf"), 1e10, -1.0])
def test_an_endless_wait_waits(timeout):
    dev = _samples.NullDevice()
    dev.set_rx_buffer(10_000)
    got = []
    thread = threading.Thread(target=lambda: got.append(dev.wait_rx(1000, timeout)), daemon=True)
    thread.start()
    thread.join(0.2)
    assert thread.is_alive(), got
    dev.dispatch_rx(BLOCK)
    thread.join(5)
    assert got == [1000]


RELEASE_WHILE_READING = """
import threading, time
import numpy as np
from pysdrlib.shm.ring import ShmWriter, ShmReader
writer = ShmWriter(1 << 22, 1)
writer.publish(np.zeros(1 << 22, np.complex64), 0)
for _ in range(5):
    reader, out, ended = ShmReader(writer.name), np.empty(1 << 22, np.complex64), []
    def read():
        try:
            while True:
                reader.read(out, 0)
        except ValueError as exc:
            ended.append(str(exc))
    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    time.sleep(0.05)
    reader.close()
    thread.join(5)
    assert ended == ["the ring is released"], ended
writer.destroy()
print("PASSED")
"""


def test_closing_a_ring_another_thread_is_reading():
    """In a process of its own: what it guards against is a segmentation fault"""
    done = subprocess.run([sys.executable, "-c", RELEASE_WHILE_READING], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "PASSED" in done.stdout, (done.returncode, done.stderr[-2000:])


@pytest.mark.parametrize("name", ["bladerf", "uhd"])
def test_a_receive_thread_that_gave_up_says_why(name, monkeypatch):
    spec = BY_NAME[name]
    monkeypatch.setattr(spec.device_module, "lib", fake_lib(spec))
    sdr = spec.device_class()
    sdr.open()
    sdr.stall_timeout = 60
    sdr.start_rx()
    sdr.device._returns["rx_error"] = "the cable fell out"
    with pytest.raises(err.StreamStalled, match="the cable fell out"):
        sdr.read(1000, timeout=5)


def test_transmit_queue_is_sized_for_the_transmit_rate():
    from pysdrlib.base.native import NativeDevice
    sized = []

    class Stub:
        TX_BUFFER_SECONDS = 0.25
        tx_channels = (0,)
        _rx_rate = 1e6
        device = type("Native", (), {"set_tx_buffer": lambda self, n: sized.append(n), "start_tx": lambda self: None})()

        def get_tx_sample_rate(self, channel):
            return 4e6

    NativeDevice._start_tx(Stub())
    assert sized == [1_000_000]
