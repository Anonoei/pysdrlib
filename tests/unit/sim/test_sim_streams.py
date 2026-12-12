"""The simulated radio's streams: drops, latest, loss, the gain search and open arguments"""
import threading
import time
import numpy as np
import pytest
import pysdrlib
from pysdrlib import units
from pysdrlib import err
from pysdrlib.base import convert
from pysdrlib.sim import Sim
from support.sim_rigs import tone_hz   # noqa: F401 (fixtures are used by name)


class TestOnDrop:
    """read/stream/sweep(on_drop=...): a block that lost samples inside it raises, or is captured again"""

    # (reads of 65 ms: a drop lands inside one even if the radio delivers for a while between the flush and the drop)
    @pytest.fixture
    def live(self):
        dev = Sim(realtime=True, block_samples=4096)
        dev.open()
        dev.initialize(freq=100e6, rate=1e6)
        dev.start_rx()
        yield dev
        dev.close()

    def test_raise_carries_the_block(self, live):
        live.read(4096, timeout=1.0)
        live.flush()   # nothing queued ahead: the drop lands inside the next read, not past its end
        live.drop(5000, after=4096)
        with pytest.raises(err.Dropped) as e:
            live.read(65536, timeout=1.0, on_drop="raise")
        assert e.value.lost == 5000 and len(e.value.samples) == 65536 and e.value.meta.gaps
        live.read(4096, timeout=1.0, on_drop="raise")   # the next block is whole again

    def test_default_returns_the_block(self, live):
        live.read(4096, timeout=1.0)
        live.flush()
        live.drop(5000, after=4096)
        _, m = live.read(65536, timeout=1.0, meta=True)
        assert sum(n for _, n in m.gaps) == 5000

    def test_stream(self, live):
        with live.stream(65536, timeout=1.0, on_drop="raise") as s:
            s.read()
            live.flush()
            live.drop(5000, after=4096)
            with pytest.raises(err.Dropped):
                s.read()

    def test_bad_policy(self, live):
        with pytest.raises(ValueError):
            live.read(10, on_drop="warn")
        with pytest.raises(ValueError):
            next(live.sweep([100e6], on_drop="sometimes"))

    def test_sweep_retries_a_step_that_lost_samples(self, live):
        real, drops = live.set_rx_freq, iter([True])
        def retune(*a, **kw):
            f = real(*a, **kw)
            if next(drops, False):   # only the first step
                live.drop(5000, after=4096)
            return f
        live.set_rx_freq = retune
        steps = list(live.sweep([100e6, 101e6], count=65536, timeout=1.0, meta=True, on_drop="retry"))
        assert [f for f, _, _ in steps] == [100e6, 101e6]
        assert all(not any(at for at, _ in m.gaps) for _, _, m in steps)

    def test_sweep_raise(self, live):
        real = live.set_rx_freq
        def retune(*a, **kw):
            f = real(*a, **kw)
            live.drop(5000, after=4096)
            return f
        live.set_rx_freq = retune
        with pytest.raises(err.Dropped):
            list(live.sweep([100e6], count=65536, timeout=1.0, on_drop="raise"))


class TestLatest:
    """read(latest=True): the newest block at the current settings"""

    @pytest.fixture
    def live(self):
        dev = Sim(realtime=True, block_samples=4096, tones=[{"freq": 100.2e6, "level": -6}])
        dev.open()
        dev.initialize(freq=100e6, rate=1e6)
        dev.start_rx()
        yield dev
        dev.close()

    def test_skips_the_backlog(self, live):
        live.read(4096, timeout=1.0)
        time.sleep(0.2)
        _, m = live.read(4096, timeout=1.0, meta=True, latest=True)
        assert m.discarded > 150_000 and not m.gaps
        total, _ = live._rx_position()
        assert total - (m.index + 4096) <= 8 * 4096   # what came in while it was read, at most (a loaded runner reads late)

    def test_skips_what_came_before_a_retune(self, live):
        live.read(4096, timeout=1.0)
        time.sleep(0.05)
        live.set_rx_freq(100.1e6)   # no flush: the queue still holds samples at 100 MHz
        x, m = live.read(8192, timeout=1.0, meta=True, latest=True)
        assert m.freq == 100.1e6 and not m.events
        assert tone_hz(x, 1e6) == pytest.approx(100_000, abs=300)

    def test_stream(self, live):
        with live.stream(4096, timeout=1.0, meta=True, latest=True) as s:
            s.read()
            time.sleep(0.1)
            _, m = s.read()
            assert m.discarded > 50_000


class TestLost:
    @pytest.fixture
    def live(self):
        dev = Sim(realtime=True, block_samples=4096)
        dev.open()
        dev.initialize(freq=100e6, rate=1e6)
        dev.start_rx()
        yield dev
        dev.close()

    def test_disconnect_raises_lost_once_drained(self, live):
        live.read(4096, timeout=1.0)
        time.sleep(0.05)
        live.disconnect()
        live.read(8192, timeout=1.0)   # what was queued is still read
        t = time.monotonic()
        with pytest.raises(err.Lost):
            live.read(1_000_000, timeout=5.0)
        assert time.monotonic() - t < 1.0   # at once, not after the stall timeout
        live.resume()
        assert live.stalled   # unplugged stays unplugged

    def test_the_samples_lost_with_the_radio_are_as_read_returns_them(self, live, monkeypatch):
        """`err.Lost.samples` are corrected as `read`'s own are: a mirrored spectrum the right way round"""
        x = np.exp(2j * np.pi * 0.1 * np.arange(1000)).astype(np.complex64)
        live.spectrum_inversion = True
        monkeypatch.setattr(live, "get_rx_inverted", lambda channel=0: True)
        calls = []
        def once_then_lost(out, timeout, slot=0):
            if calls:
                raise err.Lost("gone")
            calls.append(1)
            out[:1000] = x
            return 1000, 0
        monkeypatch.setattr(live, "_rx_read_into", once_then_lost)
        with pytest.raises(err.Lost) as e:
            live.read(2000, timeout=1.0)
        np.testing.assert_array_equal(e.value.samples, x.conj())


    def test_a_stall_is_not_lost(self, live):
        live.stall_timeout = 0.2
        live.read(4096, timeout=1.0)
        live.stall()
        live.flush()
        with pytest.raises(err.StreamStalled) as e:
            live.read(4096, timeout=2.0)
        assert not isinstance(e.value, err.Lost)


def test_a_flushed_gain_change_discards_the_block_being_made(monkeypatch):
    """A block built at the old gain but queued after the change passed for one at the new gain: `find_gain` on a loaded
    machine then settled on the wrong one"""
    monkeypatch.setattr(Sim, "_run", lambda self: None)   # the blocks are delivered here, by hand
    dev = Sim(realtime=False, block_samples=4096, tones=[(125_000, -20)], gain_ref=32)
    dev.open()
    dev.initialize(freq=100e6, rate=1e6)
    dev.set_rx_gain(units.dB(50))
    dev.start_rx()
    built, go = threading.Event(), threading.Event()
    received = dev._received
    def held(x, ch):
        out = received(x, ch)
        built.set()
        assert go.wait(5)
        return out
    monkeypatch.setattr(dev, "_received", held)
    block = threading.Thread(target=dev._deliver)
    block.start()
    assert built.wait(5)
    change = threading.Thread(target=dev.set_rx_gain, args=(units.dB(30),), kwargs={"flush": True})
    change.start()
    change.join(0.3)    # (it may wait for the block: that is the fix)
    go.set()
    block.join(5)
    change.join(5)
    assert not block.is_alive() and not change.is_alive()
    monkeypatch.setattr(dev, "_received", received)
    dev._deliver()
    x = dev.read(4096, timeout=1.0)
    dev.close()
    assert np.abs(x).max() == pytest.approx(10 ** ((30 - 52) / 20), rel=0.15)


class TestFindGain:
    """find_gain on a sim whose signal scales with gain (gain_ref) and clips at full scale"""

    def make(self, **kwargs):
        dev = Sim(realtime=True, block_samples=4096, tones=[(125_000, -20)], gain_ref=32, **kwargs)
        dev.open()
        dev.initialize(freq=100e6, rate=1e6)
        return dev

    @staticmethod
    def clip_db(level_db, ref=32):
        """total gain at which a tone at `level_db` dBFS (at `ref` dB of gain) reaches full scale in I or Q (0 dBFS)"""
        return ref - level_db

    def test_finds_the_highest_gain_that_does_not_clip(self):
        dev = self.make()
        span = dev.caps.gain_range("rx")
        f = dev.find_gain(count=8192)
        limit = (self.clip_db(-20) - span.lo) / (span.hi - span.lo)   # 52 dB
        assert f == dev.get_rx_gain() and limit - 0.03 <= f <= limit + 0.005
        assert not dev.state["rx"]   # stopped again
        dev.start_rx()
        x = dev.read(8192, timeout=1.0)
        assert 0.7 < np.abs(x.real).max() < 0.98   # within a gain step or two of full scale
        dev.close()

    def test_headroom(self):
        dev = self.make()
        dev.find_gain(count=8192)
        top = dev.get_rx_gain_db()
        dev.find_gain(count=8192, headroom_db=6)
        assert dev.get_rx_gain_db() == pytest.approx(top - 6, abs=1.5)
        dev.close()

    def test_weak_signal_gets_full_gain(self):
        dev = Sim(realtime=True, block_samples=4096, tones=[(125_000, -110)], gain_ref=32)
        dev.open()
        dev.initialize(freq=100e6, rate=1e6)
        assert dev.find_gain(count=4096) == 1.0
        dev.close()

    def test_two_channels_each_their_own(self):
        dev = self.make(channels=2, channel_db=[0, -10])   # channel 1 is 10 dB weaker: 10 dB more gain
        found = dev.find_gain(channel=[0, 1], count=8192)
        span = dev.caps.gain_range("rx")
        assert (found[1] - found[0]) * (span.hi - span.lo) == pytest.approx(10, abs=2)
        assert dev.get_rx_gain(channel=1) == found[1]
        dev.close()

    def test_settings_the_device_has(self):
        dev = self.make()
        dev.find_gain(count=4096)
        assert dev.get_rx_gain_db() in dev_settings(dev)

    def test_bursts_a_window_can_miss(self):
        # strong bursts 5 ms of every 100 ms: a 4096-sample window (4 ms) mostly misses them; the confirm read catches them
        dev = Sim(realtime=True, block_samples=4096, tones=[(125_000, -40)], gain_ref=32,
                  bursts=[{"offset": -200_000, "level": -10, "period": 0.1, "duration": 0.005}], seed=3)
        dev.open()
        dev.initialize(freq=100e6, rate=1e6)
        dev.find_gain(count=4096, confirm=250_000)
        assert dev.get_rx_gain_db() <= 32 + 10 + 1   # where the bursts (not the -40 dBFS tone) reach full scale
        dev.close()

    def test_channels_must_be_receiving(self):
        dev = self.make(channels=2)
        dev.start_rx()   # channel 0 only
        with pytest.raises(err.InvalidValue, match="rx_channels"):
            dev.find_gain(channel=[0, 1])
        dev.close()

    def test_no_rounding_warnings(self, recwarn):
        dev = self.make()
        dev.find_gain(count=4096)
        assert not [w for w in recwarn if "gain must" in str(w.message)]
        dev.close()


def test_sigmf_sink_annotates_a_gap_inside_a_block_once(tmp_path):
    import json
    from pysdrlib.file import FileSink
    dev = Sim(realtime=True, block_samples=4096)
    dev.open()
    dev.initialize(freq=100e6, rate=1e6)
    dev.start_rx()
    try:
        dev.read(10_000, timeout=1.0)
        dev.drop(5000, after=3000)
        with FileSink(tmp_path / "x.sigmf") as sink:
            for _ in range(4):
                x, m = dev.read(10_000, timeout=1.0, meta=True)
                sink.write(x, meta=m)
    finally:
        dev.close()
    notes = json.loads((tmp_path / "x.sigmf-meta").read_text())["annotations"]
    assert [a["core:comment"] for a in notes] == ["5000 samples lost before"]


def dev_settings(dev):
    from pysdrlib.base.gain import settings_of
    return settings_of(dev.caps.gains["rx"])


class TestOpenArguments:
    def test_channels_and_the_stream_can_be_given_to_open(self):
        with pysdrlib.open("sim", channels=2, block_samples=1000, sample_format="ci16", realtime=False,
                           channel_db=[0, -6]) as dev:
            assert dev.caps.channels == {"rx": 2, "tx": 0} and dev.SAMPLE_FORMAT == convert.INT16
            dev.start_rx(channels=(0, 1))
            x = dev.read(3000, timeout=2, channel=(0, 1))
            assert x.shape == (2, 3000) and np.abs(x[1]).mean() == pytest.approx(np.abs(x[0]).mean() / 2, rel=0.02)
            assert dev.block_samples == 1000
            dev.stop_rx()

    def test_reopening_with_fewer_channels(self):
        dev = Sim(channels=2, transmit=True, realtime=False)
        dev.open()
        dev.start_rx(channels=1)
        dev.close()
        dev.open(channels=1)
        assert dev.rx_channels == (0,) and dev.channel_db == [0.0] and list(dev.transmitted) == [0]
        dev.start_rx()
        assert len(dev.read(100, timeout=2)) == 100
        dev.close()

    @pytest.mark.parametrize("bad", [{"channels": 99}, {"block_samples": 0}])
    def test_out_of_range(self, bad):
        with pytest.raises(ValueError):
            pysdrlib.open("sim", **bad)


def test_a_lower_rate_while_receiving_is_not_a_shortfall():
    with pysdrlib.open("sim") as dev:
        dev.initialize(rate=20e6)
        dev.on_drop = "raise"
        dev.start_rx()
        dev.read(100_000, timeout=2)
        dev.set_rx_sample_rate(1e6, flush=True)
        end = time.monotonic() + 2.5
        while time.monotonic() < end:
            dev.read(100_000, timeout=2)
        assert dev.stats.missing == 0
        dev.stop_rx()


def test_a_radio_without_gain_modes_takes_back_the_mode_it_reports():
    """Its modes are pysdrlib's ("manual", tracking): setting the one `get_rx_gain_mode` gave (a saved control) works"""
    with Sim(realtime=False) as d:
        d.open()
        d.set_rx_gain_mode(d.get_rx_gain_mode(0), 0)
        assert d.set_rx_gain_mode("track-clip", 0) == "track-clip" and d.set_rx_gain_mode("manual", 0) == "manual"
        with pytest.raises(err.NotSupported):
            d.set_rx_gain_mode("auto", 0)


@pytest.mark.parametrize("rate", [200e3, 8e3, 1e3])
def test_a_low_rate_neither_drops_nor_stalls(rate):
    with pysdrlib.open("sim") as dev:
        dev.initialize(rate=rate)
        dev.on_drop = "raise"
        dev.start_rx()
        end = time.monotonic() + 1.5
        while time.monotonic() < end:
            dev.read(int(rate / 5), timeout=2)
        assert dev.dropped == 0


def test_a_disconnected_sim_opened_again_is_back():
    dev = Sim(realtime=False, block_samples=4096)
    dev.open()
    dev.disconnect()
    dev.close()
    dev.open()
    dev.initialize(rate=1e6)
    dev.start_rx()
    assert len(dev.read(1000, timeout=2)) == 1000
    dev.close()


def test_the_blocks_of_all_channels_are_bounded_together():
    Sim(channels=8, block_samples=Sim.MAX_BLOCK_SAMPLES // 8)
    with pytest.raises(ValueError, match="with 8 channel"):
        Sim(channels=8, block_samples=Sim.MAX_BLOCK_SAMPLES)
    dev = Sim(block_samples=Sim.MAX_BLOCK_SAMPLES)
    with pytest.raises(ValueError):
        dev.open(channels=2)


def test_the_queues_of_all_channels_are_bounded_together(monkeypatch):
    monkeypatch.setattr(Sim, "QUEUE_SAMPLES", 8000)
    with Sim(channels=4, realtime=False, block_samples=1000) as dev:
        dev.open()
        dev.initialize(rate=1e6)
        dev.on_drop = "ignore"
        dev.start_rx(channels=(0, 1, 2, 3))
        time.sleep(0.2)
        assert [dev.wait_available(0, ch) <= 2000 for ch in range(4)] == [True] * 4


def test_what_a_transmitting_sim_keeps_is_bounded(monkeypatch):
    """A server's client writes for as long as it likes: only the latest is kept"""
    monkeypatch.setattr(Sim, "TRANSMITTED_SAMPLES", 10_000)
    monkeypatch.setattr(Sim, "TRANSMITTED_BLOCKS", 50)
    sdr = Sim(transmit=True, channels=2)   # 5000 a channel
    sdr.open()
    sdr.start_tx()
    for i in range(20):
        sdr.write(np.full(1000, i / 100, np.complex64))
    assert [len(x) for x in sdr.transmitted[0]] == [1000] * 5
    assert np.allclose([x[0] for x in sdr.transmitted[0]], [0.15, 0.16, 0.17, 0.18, 0.19])
    sdr.write(np.zeros(7000, np.complex64))   # one write longer than all of it: its end
    assert [len(x) for x in sdr.transmitted[0]] == [5000]
    for _ in range(200):                      # many short ones
        sdr.write(np.zeros(1, np.complex64))
    assert len(sdr.transmitted[0]) <= 50
    sdr.close()
