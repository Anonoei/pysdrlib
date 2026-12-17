"""Device.stimulate: a burst transmitted and what comes back received, on one start"""
import numpy as np
import pytest

import pysdrlib
from pysdrlib import err


@pytest.fixture
def sdr():
    with pysdrlib.open("sim", transmit=True, realtime=False) as dev:
        dev.initialize(freq=100e6, rate=1e6)
        yield dev


def test_a_burst_goes_out_and_the_receive_covers_it(sdr):
    burst = np.full(20_000, 0.5 + 0j, np.complex64)
    x, meta = sdr.stimulate(burst, tail=0.005)
    assert len(x) >= len(burst) and meta.count == len(x) and not sdr.state["tx"] and not sdr.state["rx"]


def test_it_receives_again_after_when_it_was(sdr):
    sdr.start_rx()
    sdr.stimulate(np.zeros(1000, np.complex64))
    assert sdr.state["rx"]
    sdr.stop_rx()
    sdr.stimulate(np.zeros(1000, np.complex64), restore=True)
    assert not sdr.state["rx"]   # (it was not receiving before)
    sdr.start_rx()
    sdr.stimulate(np.zeros(1000, np.complex64), restore=False)
    assert not sdr.state["rx"]


def test_the_transmit_rate_is_the_receive_rate_and_the_quality_is_quiet_unless_clean(sdr):
    sdr.stimulate(np.zeros(1000, np.complex64))
    assert sdr.get_tx_sample_rate(0) == sdr.get_rx_sample_rate() and sdr.get_tx_quality() == "quiet"
    sdr.stimulate(np.zeros(1000, np.complex64), clean=True)
    assert sdr.get_tx_quality() == "clean"


def test_a_receiver_or_a_radio_already_transmitting_refuses():
    with pysdrlib.open("sim", realtime=False) as rx_only:
        rx_only.initialize(freq=100e6, rate=1e6)
        with pytest.raises(err.NotSupported):
            rx_only.stimulate(np.zeros(100, np.complex64))
    with pysdrlib.open("sim", transmit=True, realtime=False) as dev:
        dev.initialize(freq=100e6, rate=1e6)
        dev.start_tx()
        try:
            with pytest.raises(err.Busy):
                dev.stimulate(np.zeros(100, np.complex64))
        finally:
            dev.stop_tx()


def test_the_path_to_the_radio_lengthens_the_window(sdr):
    burst = np.full(2_000, 0.5 + 0j, np.complex64)
    near, _ = sdr.stimulate(burst, tail=0.005)
    sdr._stimulus_network = lambda: 0.1   # (a radio on a server: its round trip, more lead before the burst)
    far, _ = sdr.stimulate(burst, tail=0.005)
    assert len(far) - len(near) == pytest.approx(0.1 * 1e6, abs=2)


def test_over_a_server_it_allows_for_the_round_trip():
    pytest.importorskip("zmq")
    from pysdrlib.remote import Server
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0, allow_tx=True) as server:
        host = server.endpoint.removeprefix("tcp://")
        dev = pysdrlib.open(f"{host}/sim", init_kwargs={"transmit": True, "realtime": False})
        try:
            dev.initialize(freq=100e6, rate=1e6)
            assert 0.0 <= dev._stimulus_network() < 0.5
            x, meta = dev.stimulate(np.full(2_000, 0.5 + 0j, np.complex64), tail=0.005)
            assert len(x) >= 2_000 and meta.count == len(x)
        finally:
            dev.close()


def test_a_blocks_sample_time_is_in_the_clock_a_timed_start_takes(sdr):
    import time
    sdr.start_rx()
    _, meta = sdr.read(1000, meta=True)
    sdr.stop_rx()
    t = sdr.sample_time(meta)
    clock = sdr.get_time() if sdr.caps.timed_tx and not sdr._tx_by_host else time.time()
    assert abs(t - clock) < 5.0                      # the clock start_tx(at=) is checked against, not time.monotonic()
    assert sdr.sample_time(meta, 500) > t


def test_a_burst_goes_out_whole_and_a_past_start_is_late(sdr):
    burst = np.full(2000, 0.1 + 0j, np.complex64)
    assert sdr.write_burst(burst) == len(burst) and not sdr.state["tx"]
    with pytest.raises(err.Late) as raised:
        sdr.write_burst(burst, at=sdr.get_time() - 1.0 if sdr.caps.timed_tx else 1.0)
    assert isinstance(raised.value, err.InvalidValue) and raised.value.now > raised.value.at
    assert not sdr.state["tx"]


def test_a_retune_just_before_start_rx_has_its_settling_skipped(sdr):
    import dataclasses
    sdr.caps   # (made)
    sdr._caps = dataclasses.replace(sdr._caps, retune_settle=0.05)
    sdr.tune_rx(101e6)                  # (flush=True, the default: its settling is skipped, here after the start)
    sdr.start_rx()
    _, meta = sdr.read(1000, meta=True)
    assert meta.discarded > 0 or meta.index > 0
    sdr.stop_rx()
    sdr.start_rx()                      # (nothing was tuned since: nothing left to settle)
    _, meta = sdr.read(1000, meta=True)
    assert meta.discarded == 0


def test_over_a_server_a_late_start_carries_its_times():
    from pysdrlib.remote import RemoteDevice, Server
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0, allow_tx=True) as srv:
        d = RemoteDevice(srv.endpoint, "sim", init_kwargs={"transmit": True, "realtime": False})
        d.open()
        try:
            d.initialize(freq=100e6, rate=1e6)
            assert d.write_burst(np.full(2000, 0.1 + 0j, np.complex64)) == 2000 and not d.state["tx"]
            with pytest.raises(err.Late) as late:
                d.write_burst(np.zeros(100, np.complex64), at=1.0)
            assert abs(late.value.at - 1.0) < 0.1 and late.value.now > 1.0   # (at is in the server's clock)
        finally:
            d.close()


def test_a_queue_held_back_by_a_timed_start_is_not_a_stall(sdr):
    """A host-timed start holds the transmit queue until its time: a drain that sees nothing move waits for that"""
    import time
    sdr.stall_timeout = 0.1
    sdr._tx_stats = lambda slot=0: {"pending": 100, "written": 100}   # (nothing ever goes out)
    began = time.monotonic()
    with pytest.raises(err.StreamStalled):
        sdr._tx_drain()
    free = time.monotonic() - began
    sdr._tx_held_until = time.time() + 0.5
    began = time.monotonic()
    with pytest.raises(err.StreamStalled):
        sdr._tx_drain()
    held = time.monotonic() - began
    assert free < 0.4 and held >= 0.5 + 0.1 - 0.05


def test_now_is_a_time_start_tx_takes_on_a_radio_with_or_without_a_clock():
    import time

    import pysdrlib
    with pysdrlib.open("sim") as sdr:
        t = sdr.now()
        assert abs(t - (sdr.get_time() if sdr.caps.timed_tx and not sdr._tx_by_host else time.time())) < 1.0
        assert pysdrlib.has("now")


def test_an_exact_rate_refuses_what_the_radio_can_only_come_near():
    import pytest

    import pysdrlib
    from pysdrlib import err
    with pysdrlib.open("sim") as sdr:
        sdr.set_rx_sample_rate(1e6)
        real = sdr._tune_rate
        def near(rate, *a, **k):
            made = real(rate, *a, **k)
            return made if rate == 1e6 else made + 500.0    # (a radio that makes the rate nearest the one asked for)
        sdr._tune_rate = near
        with pytest.raises(err.InvalidValue):
            sdr.set_rx_sample_rate(2e6, exact=True)
        assert sdr.get_rx_sample_rate() == 1e6
        assert sdr.set_rx_sample_rate(2e6, exact=1000) is not None


def test_a_long_read_tells_its_progress_and_can_end_early():
    import pysdrlib
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        sdr.start_rx()
        seen = []
        x, m = sdr.read(300_000, timeout=5, meta=True, progress=lambda done, total, part: seen.append((done, total, len(part))))
        assert len(x) == 300_000 and m.count == 300_000 and len(seen) >= 3 and seen[-1][0] == 300_000
        y = sdr.read(300_000, timeout=5, progress=lambda done, total, part: done >= 100_000)
        assert 100_000 <= len(y) < 300_000


def test_a_host_too_busy_to_write_in_time_starts_the_stimulus_again_further_ahead():
    import time
    with pysdrlib.open("sim", transmit=True, air="busy", realtime=True) as dev:
        dev.initialize(freq=100e6, rate=1e6)
        if not (dev.caps.timed_tx and dev.caps.timed_start):
            pytest.skip("needs a timed transmit")
        real, calls = dev.start_tx, []
        def slow(*a, **k):
            calls.append(k.get("at"))
            if len(calls) == 1:
                time.sleep(0.15)    # (a computer under load: the first start is past its time before the burst can go)
            return real(*a, **k)
        dev.start_tx = slow
        burst = np.ones(2048, np.complex64) * np.float32(0.1)
        x, m = dev.stimulate(burst, 0.1)
        assert len(calls) == 2 and calls[1] - calls[0] > 0.0
        assert len(x) > len(burst)


def test_a_long_read_of_the_newest_tells_its_progress():
    import pysdrlib
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        sdr.start_rx()
        seen = []
        x = sdr.read(300_000, timeout=5, latest=True, progress=lambda done, total, part: seen.append(done))
        assert len(x) == 300_000 and seen[-1] == 300_000 and len(seen) > 1
