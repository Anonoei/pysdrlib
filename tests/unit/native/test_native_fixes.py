"""Regressions of the native receive path and its Python side (`base/native.py`), on the real `_samples` extension
(NullDevice, the simulator and the shared-memory ring). The UHD driver's C++ is in test_uhd_native.py.
"""
import math
import struct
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
        _tx_at = None
        _tx_hold = None
        device = type("Native", (), {"set_tx_buffer": lambda self, n: sized.append(n), "start_tx": lambda self: None, "start_tx_at": lambda self, t: None})()

        def get_tx_sample_rate(self, channel):
            return 4e6

    NativeDevice._start_tx(Stub())
    assert sized == [1_000_000]


def test_a_ring_header_ahead_of_its_reservation_gives_no_more_than_the_ring_holds():
    capacity = 16
    segment = bytearray(_samples.shm_segment_size(capacity))
    _samples.ShmRing(segment, capacity, 1)
    struct.pack_into("<Q", segment, 64, 10**9)   # `head`, with nothing reserved: a writer that is not one
    got, first = _samples.ShmRing(segment).read(np.zeros(1 << 22, np.complex64), 0)
    assert (got, first) == (capacity, 0)


@pytest.mark.parametrize("capacity", [2**61 + 16, 2**61 - 3968, 2**64 - 1])
def test_a_ring_whose_size_wraps_around_is_refused(capacity):
    with pytest.raises(ValueError, match="too small"):
        _samples.ShmRing(bytearray(_samples.shm_segment_size(16)), capacity, 1)


@pytest.mark.parametrize("make", [lambda n: _samples.Ring().reset(n), lambda n: _samples.NullDevice().set_rx_buffer(n)],
                         ids=["Ring", "set_rx_buffer"])
def test_a_queue_whose_size_wraps_around_is_refused(make):
    with pytest.raises(ValueError, match="too large"):
        make(2**63 + 16)


@pytest.mark.parametrize("level", _samples.air_levels())
@pytest.mark.parametrize("index", [3, 4, 5], ids=["wall_index", "rate_tx", "delay"])
def test_a_path_that_is_not_finite_mixes_without_reading_outside_the_filter(level, index):
    p = np.zeros(25)
    p[1] = p[4] = 1e6   # the two rates
    p[7] = 3e8          # light
    for bad in (np.nan, np.inf, -np.inf):
        p[index] = bad
        _samples.air_mix(np.zeros(2000, np.complex64), np.zeros(100, np.complex64), 0, p, False, level)


def test_buffers_that_are_not_contiguous_are_refused():
    dev = _samples.NullDevice()
    dev.set_rx_buffer(1000)
    with pytest.raises(ValueError, match="contiguous"):
        dev.dispatch_rx(np.zeros(2000, np.int8)[::-1])
    with pytest.raises(ValueError, match="contiguous"):
        _samples.ShmRing(memoryview(bytearray(_samples.shm_segment_size(16)))[::-1], 16, 1)


@pytest.mark.parametrize("out", [np.zeros(20, np.complex64)[::2], np.zeros(10, np.float32)], ids=["strided", "float32"])
def test_what_is_written_in_place_is_never_a_converted_copy(out):
    dev = _samples.NullDevice()
    dev.set_rx_buffer(1000)
    dev.dispatch_rx(np.full(20, 64, np.int8))
    segment = bytearray(_samples.shm_segment_size(16))
    ring = _samples.ShmRing(segment, 16, 1)
    for call in (lambda: dev.read_rx_into(out, 0.0), lambda: ring.read(out, 0), lambda: _samples.clip_unit(out),
                 lambda: _samples.tone_add(out, 0.0, 0.1), lambda: _samples.decode_into(bytes(40), out, "int", 8, 8)):
        with pytest.raises(TypeError):
            call()
    assert dev.rx_stats()["pending"] == 10   # nothing was taken from the queue


def test_one_ddc_from_several_threads():
    ddc = _samples.Ddc(1e6, 44100.0)   # (with a resampler, whose buffer grows and shrinks)
    block = np.ones(100_000, np.complex64)

    def work(k):
        for i in range(30):
            ddc.process(block[:len(block) - 1000 * ((i + k) % 7)])
            if k == 0:
                ddc.shift = 1000.0 * i
            elif k == 1 and i % 10 == 9:
                ddc.skip(5000)
            assert ddc.pending >= 0
    threads = [threading.Thread(target=work, args=(k,)) for k in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ddc.reset()
    assert sum(len(ddc.process(block)) for _ in range(5)) > 10_000   # (it still works)


def reference_notch(x, offset, width, rate, blocks):
    """The notch (dsp/notch.hpp) a sample at a time in float32, fed in `blocks` as the extension is"""
    f = np.float32
    step, r = 2 * math.pi * offset / rate, 1.0 - math.pi * width / rate
    sr, si, k, norm = f(math.cos(step)), f(-math.sin(step)), f(r), f((1 + r) / 2)
    phase, x1r, x1i, y1r, y1i = 0.0, f(0), f(0), f(0), f(0)
    out, at = np.empty_like(x), 0
    for n in blocks:
        done = 0
        while done < n:
            run = min(n - done, 4096)
            pr, pi = f(math.cos(phase)), f(-math.sin(phase))
            for i in range(at, at + run):
                xr, xi = x[i].real, x[i].imag
                mr, mi = xr * pr - xi * pi, xr * pi + xi * pr
                yr, yi = mr - x1r + k * y1r, mi - x1i + k * y1i
                x1r, x1i, y1r, y1i = mr, mi, yr, yi
                wr, wi = yr * norm, yi * norm
                out[i] = complex(pr * wr + pi * wi, pr * wi - pi * wr)
                pr, pi = pr * sr - pi * si, pr * si + pi * sr
            phase = math.fmod(phase + step * run, 2 * math.pi)
            at += run
            done += run
    return out


def test_a_notch_is_exact_across_blocks():
    blocks = (1, 5000, 999)
    rng = np.random.default_rng(1)
    x = (rng.uniform(-1, 1, sum(blocks)) + 1j * rng.uniform(-1, 1, sum(blocks))).astype(np.complex64)
    dev = _samples.NullDevice()
    dev.set_format("float", 32, 32, False)
    dev.set_rx_notches([(1e5, 1e3)], 2e6)
    dev.set_rx_buffer(10_000)
    at = 0
    for n in blocks:
        dev.dispatch_rx(x[at:at + n])
        at += n
    np.testing.assert_array_equal(dev.read_rx(), reference_notch(x, 1e5, 1e3, 2e6, blocks))
