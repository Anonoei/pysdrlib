"""RxMeta.heard (stream(heard=)), set_rx_channels and rate_warning"""
import pytest

import pysdrlib
from pysdrlib import err
from pysdrlib.base.stream import RxEvent


def test_a_stream_hands_the_events_it_heard_to_the_next_block():
    with pysdrlib.open("sim", realtime=False) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        with sdr.stream(10_000, meta=True, heard={"unlocked", "locked"}) as s:
            blocks = iter(s)
            _, first = next(blocks)
            assert first.heard == ()
            sdr._emit(RxEvent("unlocked", 0, 12_345, detail="ref_locked"))
            sdr._emit(RxEvent("stall", 0, 1))   # (a kind not asked for)
            _, second = next(blocks)
            assert [(e.kind, e.index) for e in second.heard] == [("unlocked", 12_345)]
            _, third = next(blocks)
            assert third.heard == ()
            sdr._emit(RxEvent("locked", 0, 99))
            assert [e.kind for e in s.heard] == ["locked"]   # (no block carried it: the loop ends here)
        assert not sdr._listeners   # (and the stream stopped listening)


def test_a_stream_that_asks_for_nothing_hears_nothing():
    with pysdrlib.open("sim", realtime=False) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        with sdr.stream(1000, meta=True) as s:
            sdr._emit(RxEvent("unlocked", 0, 1))
            assert next(iter(s))[1].heard == () and s.heard == ()


def test_the_channels_of_a_running_stream_change():
    with pysdrlib.open("sim", realtime=False, channels=2) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        assert sdr.set_rx_channels((0, 1)) == (0, 1) and sdr.rx_channels == (0, 1) and not sdr.state["rx"]
        sdr.start_rx()
        assert sdr.read(1000, channel=(0, 1)).shape == (2, 1000)
        assert sdr.set_rx_channels([1]) == (1,) and sdr.state["rx"] and sdr.rx_channels == (1,)
        assert sdr.read(1000, channel=1).shape == (1000,)
        assert sdr.set_rx_channels((1,)) == (1,)   # (as it is: nothing is restarted)
        sdr.stop_rx()


def test_a_stream_that_will_not_start_with_the_new_channels_is_put_back(monkeypatch):
    with pysdrlib.open("sim", realtime=False, channels=2) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        sdr.start_rx()
        real = sdr.start_rx
        calls = []
        def start(channels=None, **k):
            calls.append(channels)
            if channels == (1,):
                raise err.NotSupported("no")
            return real(channels=channels, **k)
        monkeypatch.setattr(sdr, "start_rx", start)
        with pytest.raises(err.NotSupported):
            sdr.set_rx_channels((1,))
        assert calls == [(1,), (0,)] and sdr.state["rx"] and sdr.rx_channels == (0,)
        sdr.stop_rx()


def test_rate_warning_says_what_the_radio_cannot_do(monkeypatch):
    with pysdrlib.open("sim", realtime=False) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        assert sdr.rate_warning() == ""
        monkeypatch.setattr(type(sdr.caps), "max_rate", lambda self, channels=1: 2.56e6 if channels == 1 else 1.0e6)
        assert sdr.rate_warning(2.4e6) == ""
        assert "over the 2.56 MS/s" in sdr.rate_warning(3e6) and "expected to lose samples" in sdr.rate_warning(3e6)
        assert "streaming 2 channels" in sdr.rate_warning(2e6, channels=(0, 1))
