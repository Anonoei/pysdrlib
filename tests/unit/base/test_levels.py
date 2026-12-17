"""base.levels: a block put on one gain across the gain changes inside it"""
import numpy as np
import pytest

from pysdrlib.base import levels
from pysdrlib.base.stream import Event, RxMeta


def meta(*events, count=100):
    return RxMeta(index=0, count=count, freq=100e6, rate=1e6, events=tuple(events))


def test_a_block_at_the_reference_gain_is_left_alone():
    x = np.ones(100, np.complex64)
    out, end = levels.to_gain(x, meta(), 30.0, 30.0)
    assert out is x and end == 30.0


def test_a_block_at_another_gain_is_scaled_whole():
    x = np.ones(100, np.complex64)
    out, end = levels.to_gain(x, meta(), 20.0, 30.0)   # 10 dB less gain: the signal was 10 dB weaker than it would be at 30
    assert end == 20.0 and out is not x and np.allclose(out, 10 ** 0.5) and np.all(x == 1)


def test_each_stretch_between_changes_is_scaled_by_its_own_gain():
    x = np.ones(100, np.complex64)
    out, end = levels.to_gain(x, meta(Event(40, "gain", 10.0), Event(70, "gain", 30.0)), 30.0, 30.0)
    assert end == 30.0
    assert np.allclose(out[:40], 1) and np.allclose(out[40:70], 10 ** 1.0) and np.allclose(out[70:], 1)


def test_other_channels_and_other_kinds_are_not_gain_changes():
    m = meta(Event(10, "gain", 5.0, channel=1), Event(20, "freq", 101e6), Event(30, "gain", "loud"))
    assert levels.gain_changes(m) == [] and levels.to_gain(np.ones(100, np.complex64), m, 30.0, 30.0)[0].sum() == 100


def test_read_puts_a_block_on_one_gain_across_a_change():
    import pysdrlib
    from pysdrlib import units
    with pysdrlib.open("sim", tones=[(100e3, -30)], noise=-100, gain_ref=30, realtime=False, sample_format="cf32") as sdr:
        sdr.initialize(freq=100e6, rate=1e6, rx_gain=units.dB(20))
        sdr.start_rx()
        ref = sdr.get_rx_gain_db()
        level = lambda x: 20 * np.log10(np.abs(x).mean())
        before = level(sdr.read(40_000, at_gain=ref))
        sdr.set_rx_gain(units.dB(ref + 10), flush=True)
        for _ in range(10):   # (the block that has the change: the tone is steady, so the level stays through it)
            x, m = sdr.read(40_000, meta=True, at_gain=ref)
            if m.gain_db == ref and any(e.kind == "gain" for e in m.events):
                break
        assert abs(level(x) - before) < 1.0
        rest = level(sdr.read(40_000, at_gain=ref))   # (and after it)
        assert abs(rest - before) < 1.0
        sdr.stop_rx()
        assert sdr._gain_seen == {0: ref + 10}


def test_the_gain_event_is_the_total_also_for_a_stage():
    import pysdrlib
    with pysdrlib.open("sim", realtime=False) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        stage = next(iter(sdr.rx_gain_stages()))
        sdr.start_rx()
        sdr.read(10_000)
        sdr.set_rx_gain_db(5.0, stage=stage, flush=False)
        seen = []
        for _ in range(30):   # (the sim reads ahead: the event is past the first 131072 samples)
            _, m = sdr.read(10_000, meta=True)
            seen += [e.value for e in m.events if e.kind == "gain"]
            if seen:
                break
        assert seen and seen[-1] == pytest.approx(sdr.get_rx_gain_db())
        sdr.stop_rx()


@pytest.mark.parametrize("flush", [True, False])
def test_at_gain_follows_a_change_a_latest_read_skipped(flush):
    """`read(latest=True)` skips what was queued, a gain change with it: the block is still put on the gain asked for"""
    import time

    import pysdrlib
    from pysdrlib import units
    with pysdrlib.open("sim") as d:
        d.initialize(freq=100e6, rate=1e6)
        d.set_rx_gain(units.dB(20))
        d.start_rx()
        d.read(20000, at_gain=20)
        d.set_rx_gain(units.dB(40), flush=flush)
        time.sleep(0.3)
        x, m = d.read(20000, meta=True, at_gain=20, latest=True)
        assert m.gain_end_db == 40.0
        assert abs(20 * np.log10(np.sqrt(np.mean(abs(x) ** 2))) - -26.0) < 0.5   # the sim's level is the same at any gain


def test_a_block_read_as_received_can_be_put_on_a_gain_after():
    import time

    import pysdrlib
    from pysdrlib import units
    with pysdrlib.open("sim") as d:
        d.initialize(freq=100e6, rate=1e6)
        d.set_rx_gain(units.dB(20))
        d.start_rx()
        d.read(20000, meta=True)
        d.set_rx_gain(units.dB(40), flush=False)
        time.sleep(0.3)
        x, m = d.read(20000, meta=True, latest=True)   # (the change was among the skipped samples)
        assert m.gain_start_db == 40.0 and m.gain_end_db == 40.0
        y = d.put_on_gain(x, m, 20)
        assert np.allclose(np.abs(y), np.abs(x) * 10 ** (-20 / 20), rtol=1e-4)
        assert y is not x


def test_join_takes_the_gain_at_the_end_from_the_last_piece():
    a = RxMeta(0, 10, 1e6, 1e6, gain_start_db=20.0, gain_end_db=20.0)
    b = RxMeta(10, 10, 1e6, 1e6, gain_start_db=20.0, gain_end_db=30.0)
    j = RxMeta.join([a, b])
    assert j.gain_start_db == 20.0 and j.gain_end_db == 30.0
