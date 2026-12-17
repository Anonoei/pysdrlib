"""Sensors, the device's clock and a timed start: the same calls on every radio, `caps` saying which has them"""
import time

import pytest

import pysdrlib
from pysdrlib import err


def test_every_driver_has_sensors_and_says_whether_it_has_a_clock(sdr, spec):
    assert isinstance(sdr.sensors(), dict)
    clocked = spec.driver == "b210"
    assert sdr.caps.hardware_time == clocked and sdr.caps.timed_start == clocked
    if not clocked:
        for call in (sdr.get_time, sdr.set_time):
            with pytest.raises(err.NotSupported):
                call()
        with pytest.raises(err.InvalidValue):   # (it starts by the computer's clock: 1970 is past)
            sdr.start_rx(at=1.0)
        assert not sdr.state["rx"]


def test_a_radio_without_a_clock_starts_by_the_computers(make_sdr, spec):
    sdr = make_sdr()
    sdr.open()
    if sdr.caps.timed_start:
        return
    at = time.time() + 0.3
    sdr.start_rx_at(at)
    try:
        assert sdr.state["rx"]
        sent = sdr.device.of("start_rx_after") if hasattr(sdr.device, "of") else []
        if sent:   # (the extension waits, to the microsecond, and is told how long: its first start has no latency to allow)
            assert 0.2 < sent[-1][0] <= 0.3
        else:
            assert 0 <= time.time() - at < 0.1
    finally:
        sdr.stop_rx()
    if sdr.caps.channels.get("tx") and not sdr.caps.timed_tx:
        sdr.start_tx_at(time.time() + 0.3)   # (a native one returns at once and holds its first sample until then)
        try:
            assert sdr.state["tx"]
        finally:
            sdr.stop_tx()


def test_a_usrp_starts_the_stream_at_the_time(make_sdr, spec):
    if spec.driver != "b210":
        return
    sdr = make_sdr()
    sdr.open()
    sdr.device._returns["time_now"] = lambda: 10.0
    sdr.set_time(5.0, at_pps=True)
    assert sdr.device.of("set_time_next_pps")[-1] == (5.0,)
    with pytest.raises(err.InvalidValue):
        sdr.start_rx(at=9.0)
    sdr.start_rx(at=12.5)
    assert sdr.device.of("start_rx_at")[-1] == (12.5,) and not sdr.device.of("start_rx")
    sdr.stop_rx()
    sdr.start_rx()
    assert sdr.device.of("start_rx")
    sdr.close()


def test_a_start_stopped_before_its_time_stays_queued_in_a_usrp(make_sdr, spec):
    if spec.driver != "b210":
        return
    sdr = make_sdr()
    sdr.open()
    sdr.device._returns["time_now"] = lambda: 10.0
    sdr.start_rx(at=15.0)
    sdr.stop_rx()
    with pytest.raises(err.Busy):
        sdr.start_rx(at=11.0)
    assert not sdr.state["rx"]
    sdr.stall_timeout = 0.05
    sdr.start_rx()                 # waits behind the queued one: no stall meanwhile
    time.sleep(0.15)
    sdr.get_samples()
    sdr.stop_rx()
    sdr.close()
    sdr.open()
    sdr.device._returns["time_now"] = lambda: 10.0
    sdr.start_rx(at=11.0)          # opened again: nothing queued
    sdr.close()


def test_a_timed_start_on_the_sim():
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        sdr.set_time(100.0)
        assert 100.0 <= sdr.get_time() < 101.0
        sdr.stall_timeout = 0.2        # (shorter than the wait for the start: that is not a stall)
        began = time.monotonic()
        sdr.start_rx(at=100.6)
        x, m = sdr.read(1000, timeout=3.0, meta=True)
        assert time.monotonic() - began >= 0.4
        assert m.hw_time == pytest.approx(100.6, abs=1e-3) and len(x) == 1000


def test_time_and_a_timed_start_over_a_server():
    from pysdrlib.remote import Server
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as server:
        sdr = pysdrlib.device("remote", server.endpoint, "sim")
        sdr.open()
        try:
            sdr.initialize(freq=100e6, rate=1e6)
            assert sdr.caps.timed_start and sdr.sensors() == {"ref_locked": True, "lo_locked": True}
            sdr.set_time(50.0)
            sdr.start_rx(at=sdr.get_time() + 0.3)
            x, m = sdr.read(1000, timeout=3.0, meta=True)
            assert 50.0 < m.hw_time < 52.0
        finally:
            sdr.close()


@pytest.mark.parametrize("change", [lambda s: s.set_rx_sample_rate(2e6), lambda s: s.set_freq_correction(10)],
                         ids=["rate", "ppm"])
def test_a_new_rate_before_a_timed_start_is_not_a_stall(change):
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        sdr.stall_timeout = 0.2
        sdr.start_rx(at=sdr.get_time() + 0.6)
        change(sdr)
        assert len(sdr.read(1000, timeout=3.0)) == 1000


def test_a_usrp_starts_transmitting_at_the_time(make_sdr, spec):
    sdr = make_sdr()
    sdr.open()
    if spec.driver != "b210":
        assert not sdr.caps.timed_tx
        if sdr.caps.channels.get("tx"):
            with pytest.raises(err.InvalidValue):   # (the computer's clock: 1970 is past)
                sdr.start_tx(at=1.0)
        return
    assert sdr.caps.timed_tx
    sdr.device._returns["time_now"] = lambda: 10.0
    for past in (9.0, 10.0):
        with pytest.raises(err.InvalidValue):
            sdr.start_tx(at=past)
    with pytest.raises(err.InvalidValue):
        sdr.start_tx(at=float("nan"))
    assert not sdr.state["tx"]
    sdr.start_tx(at=12.5)
    assert sdr.device.of("start_tx_at")[-1] == (12.5,) and not sdr.device.of("start_tx")
    sdr.stop_tx()
    sdr.start_tx()
    assert sdr.device.of("start_tx")
    sdr.close()


def test_a_server_that_does_not_transmit_has_no_timed_transmit():
    from pysdrlib.base import caps as _caps
    caps = _caps.Capabilities(driver="x", channels={"rx": 1, "tx": 1}, timed_tx=True, tx_rx_latency=1e-6, full_duplex=True)
    quiet = _caps.without_tx(caps)
    assert not quiet.timed_tx and quiet.tx_rx_latency is None


def test_a_usrp_tunes_its_transmitter_when_a_transmit_stream_starts(make_sdr, spec):
    """The first tuning of a B2xx's transmit synthesizer puts a short carrier on the air: a program that only receives
    never makes it (`initialize` tunes the transmitter in name only), and one that transmits makes it at `start_tx`"""
    if spec.driver != "b210":
        return
    sdr = make_sdr()
    sdr.open()
    try:
        sdr.initialize(freq=915e6, rate=1e6)
        assert sdr.get_tx_freq() == 915e6 and not sdr.device.of("set_tx_freq")
        sdr.start_rx()
        sdr.stop_rx()
        assert not sdr.device.of("set_tx_freq")
        sdr.start_tx()
        assert {f for f, _ in sdr.device.of("set_tx_freq")} == {915e6}
        sdr.set_tx_freq(916e6)   # (while transmitting, it is at once)
        assert sdr.device.of("set_tx_freq")[-1][0] == 916e6
        sdr.stop_tx()
        sdr.set_tx_freq(917e6)
        assert sdr.device.of("set_tx_freq")[-1][0] == 916e6
        sdr.start_tx()
        assert sdr.device.of("set_tx_freq")[-1][0] == 917e6
        sdr.stop_tx()
        count = len(sdr.device.of("set_tx_freq"))
        sdr.start_tx()
        assert len(sdr.device.of("set_tx_freq")) == count   # (already there)
        sdr.stop_tx()
    finally:
        sdr.close()


def test_a_start_by_the_computers_clock_over_a_server_waits_for_it():
    """The call returns when the radio starts, so the client's timeout is for a start `at` seconds ahead as well"""
    from pysdrlib.remote import Server
    server = Server("tcp://127.0.0.1:0", devices=["sim"], allow_tx=True)
    server.start()
    try:
        with pysdrlib.open(f"{server.endpoint}/sim", timeout=0.5, init_kwargs={"transmit": True}) as sdr:
            assert not sdr.caps.timed_tx   # (no clock to transmit by: the server's computer's)
            at = time.time() + 1.2
            sdr.start_tx_at(at)
            assert sdr.state["tx"]
            sdr.stop_tx()
    finally:
        server.stop()


def test_a_client_finds_the_servers_clock_and_starts_by_it(monkeypatch):
    """A server whose computer's clock is 5 s ahead: the client's `at` goes to it in the server's time"""
    import types

    from pysdrlib.remote import Server, _server_choosing
    monkeypatch.setattr(_server_choosing, "time", types.SimpleNamespace(time=lambda: time.time() + 5.0))
    server = Server("tcp://127.0.0.1:0", devices=["sim"], allow_tx=True)
    server.start()
    try:
        with pysdrlib.open(f"{server.endpoint}/sim", timeout=0.5, init_kwargs={"transmit": True}) as sdr:
            clock = sdr.sync_clock()
            assert clock["offset"] == pytest.approx(5.0, abs=0.05) and clock["error"] < 0.05
            args, kwargs, lead = sdr._start_by_server_clock("start_tx", (), {"at": 100.0})
            assert kwargs["at"] == pytest.approx(105.0, abs=0.05)
            args, kwargs, lead = sdr._start_by_server_clock("start_tx", (None, None, 100.0), {})
            assert args[2] == pytest.approx(105.0, abs=0.05) and not kwargs
    finally:
        server.stop()


def test_a_start_by_the_computers_clock_is_early_by_what_the_last_start_took(make_sdr, spec):
    """The radio took 80 ms from `start_rx` to its first samples (the first delivery's 20 ms of samples came before it, so
    it began sampling 60 ms after the call): a start for a time is made 60 ms before it"""
    sdr = make_sdr()
    sdr.open()
    if sdr.caps.timed_start or not hasattr(sdr, "_learn_start") or not hasattr(sdr.device, "of"):
        return
    sdr.initialize(rate=1e6)
    sdr.device._returns["rx_start_latency"] = lambda slot=0: (0.08, 20_000)
    assert sdr.rx_start_latency is None
    sdr._learn_start(0)
    assert sdr.rx_start_latency == pytest.approx(0.06)
    sdr.device._returns["rx_start_latency"] = lambda slot=0: (0.02, 0)   # (the next: smoothed, not replaced)
    sdr._learn_start(0)
    assert 0.03 < sdr.rx_start_latency < 0.06
    sdr._start_lead["rx"] = 0.06
    sdr.start_rx_at(time.time() + 0.5)
    try:
        assert 0.43 < sdr.device.of("start_rx_after")[-1][0] <= 0.44   # 0.5 s less 60 ms
    finally:
        sdr.stop_rx()


def test_a_start_far_enough_ahead_times_the_radios_start_first(make_sdr, spec, monkeypatch):
    from pysdrlib.base import settings
    sdr = make_sdr()
    sdr.open()
    if sdr.caps.timed_start or not hasattr(sdr, "_calibrate_rx_start"):
        return
    monkeypatch.setattr(settings.native, "CALIBRATE_MIN", 0.1)
    calls = []
    monkeypatch.setattr(sdr, "_calibrate_rx_start", lambda: calls.append(1))
    sdr.start_rx_at(time.time() + 0.3)
    sdr.stop_rx()
    assert calls == [1]
