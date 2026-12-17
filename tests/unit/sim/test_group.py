"""RxGroup: radios started at one instant, read aligned (simulated radios in an air; no hardware)."""
from dataclasses import replace

import pytest

import pysdrlib
from pysdrlib import err
from pysdrlib.air import Air
from pysdrlib.group import RxGroup


@pytest.fixture
def pair(tmp_path):
    air = Air("group-test", directory=str(tmp_path))
    radios = [pysdrlib.open("sim", air=air) for _ in range(2)]
    for r in radios:
        r.initialize(freq=915e6, rate=1e6)
    yield radios
    for r in radios:
        r.close()


def test_both_start_at_one_time(pair):
    with RxGroup(pair) as g:
        t = g.start(lead=0.3)
        got = g.read(50_000)
    assert got.ok and got.offsets == [0.0, 0.0]
    assert [m.hw_time for m in got.meta] == [t, t] and all(len(x) == 50_000 for x in got.samples)


def test_a_given_time_is_used(pair):
    now = pair[0].get_time()
    with RxGroup(pair) as g:
        assert g.start(at=now + 0.4) == now + 0.4


def test_a_lost_block_is_flagged_not_hidden(pair):
    with RxGroup(pair) as g:
        g.start(lead=0.3)
        got = g.read(10_000)
        lossy = [got.meta[0], replace(got.meta[1], gaps=((100, 5),))]   # a loss in one radio's stream
        again = g._aligned(got.samples, lossy)
    assert got.ok and not again.ok and again.meta[1].gaps == ((100, 5),)


def test_unaligned_starts_are_not_ok(pair):
    with RxGroup(pair) as g:
        g.start(lead=0.3)
        got = g.read(1000)
        late = [got.meta[0], replace(got.meta[1], hw_time=got.meta[1].hw_time + 1e-3)]
        assert not g._aligned(got.samples, late).ok


def test_hardware_is_refused_unless_allowed(pair, monkeypatch):
    import pysdrlib.group as group
    monkeypatch.setattr(group, "_is_hardware", lambda d: True)
    with pytest.raises(err.InvalidValue, match="allow_hardware"):
        RxGroup(pair)
    RxGroup(pair, allow_hardware=True)


def test_needs_two_distinct_radios(pair):
    with pytest.raises(err.InvalidValue):
        RxGroup(pair[:1])
    with pytest.raises(err.InvalidValue):
        RxGroup([pair[0], pair[0]])


def test_a_radio_without_timed_start_is_refused(pair):
    pair[1].caps.timed_start = False
    with pytest.raises(err.NotSupported, match="timed_start"):
        RxGroup(pair)


def test_stop_ends_the_streams(pair):
    g = RxGroup(pair)
    g.start(lead=0.2)
    g.stop()
    assert not any(d.state["rx"] for d in pair)
    with pytest.raises(err.Busy):
        g.read(10)


def test_seconds_reads_each_radios_time(pair):
    pair[1].set_rx_sample_rate(2e6)
    with RxGroup(pair) as g:
        g.start(lead=0.3)
        got = g.read(seconds=0.02)
    assert [len(x) for x in got.samples] == [20_000, 40_000]
    with pytest.raises(err.InvalidValue):
        got.stack()


def test_stack_joins_equal_blocks(pair):
    with RxGroup(pair) as g:
        g.start(lead=0.3)
        assert g.read(1000).stack().shape == (2, 1000)
        with pytest.raises(err.InvalidValue):
            g.read()


def test_losses_are_events_and_counts(pair):
    seen = []
    with RxGroup(pair) as g:
        g.on_event(seen.append)
        g.start(lead=0.3)
        got = g.read(1000)
        lossy = [got.meta[0], replace(got.meta[1], gaps=((10, 7),))]
        g._report(g._aligned(got.samples, lossy))
    assert g.lost == [0, 7] and [(e.kind, e.radio, e.missing) for e in seen] == [("loss", 1, 7)]
    assert list(g.events) == seen


def test_misalignment_is_an_event_and_a_bad_callback_is_skipped(pair):
    seen = []
    with RxGroup(pair) as g:
        g.on_event(lambda e: 1 / 0)
        g.on_event(seen.append)
        g.start(lead=0.3)
        got = g.read(1000)
        late = [got.meta[0], replace(got.meta[1], hw_time=got.meta[1].hw_time + 1e-3)]
        g._report(g._aligned(got.samples, late))
    assert [e.kind for e in seen] == ["misaligned"] and seen[0].value == pytest.approx(1e-3, abs=1e-6)


def test_resync_starts_again_together(pair):
    with RxGroup(pair) as g:
        t1 = g.start(lead=0.2)
        g.read(1000)
        g.lost[0] = 5
        t2 = g.resync(lead=0.2)
        got = g.read(1000)
    assert t2 > t1 and g.lost == [0, 0] and got.ok


def test_a_radios_overload_and_stall_reach_the_group_with_its_number(pair):
    from pysdrlib.base.stream import RxMeta
    seen = []
    with RxGroup(pair) as g:
        g.on_event(seen.append)
        g.start(lead=0.3)
        pair[1]._announce(RxMeta(index=0, count=10, freq=915e6, rate=1e6, overload=0.5))
        pair[0]._announce_stall(err.StreamStalled("stuck"))
        pair[0]._announce(RxMeta(index=0, count=10, freq=915e6, rate=1e6, gaps=((0, 3),)))   # (loss: the group counts it itself)
    assert [(e.kind, e.radio) for e in seen] == [("overload", 1), ("stall", 0)]
    assert not pair[0]._listeners


def test_a_stream_announces_a_stall_with_the_index_it_stopped_at():
    sdr = pysdrlib.device("sim", stall_timeout=0.3)
    sdr.open()
    sdr.initialize(freq=100e6, rate=1e6)
    got = []
    sdr.on_event(got.append)
    try:
        with pytest.raises(err.StreamStalled):
            with sdr.stream(4096, meta=True) as rx:
                for i, (x, m) in enumerate(rx):
                    if i == 2:
                        sdr.stall(1.0)
    finally:
        sdr.close()
    assert [e.kind for e in got] == ["stall"] and got[0].index >= 3 * 4096


def test_a_simulated_lock_and_overload_reach_meta_and_events(monkeypatch):
    from pysdrlib.base import settings
    monkeypatch.setattr(settings.events, "LOCK_CHECK", 0.0)
    sdr = pysdrlib.device("sim", realtime=False)
    sdr.open()
    sdr.initialize(freq=100e6, rate=1e6)
    got = []
    sdr.on_event(got.append)
    sdr.start_rx()
    try:
        x, m = sdr.read(1000, meta=True)
        assert m.ref_locked is True
        sdr.set_locked(ref=False)
        x, m = sdr.read(1000, meta=True)
        assert m.ref_locked is False
        sdr.set_locked(ref=True)
        sdr.overload(0.4)
        x, m = sdr.read(1000, meta=True)
        assert m.ref_locked is True and m.overload == 0.4
        assert [e.kind for e in got] == ["unlocked", "overload", "locked"] or [e.kind for e in got] == ["unlocked", "locked", "overload"]
    finally:
        sdr.close()


def test_a_retune_while_reading_reaches_on_event():
    sdr = pysdrlib.device("sim", realtime=False)
    sdr.open()
    sdr.initialize(freq=100e6, rate=1e6)
    got = []
    sdr.on_event(got.append)
    sdr.start_rx()
    try:
        sdr.read(1000)
        sdr.set_rx_freq(101e6, flush=False)
        for _ in range(400):   # (the change is marked where the stream is, a block or two ahead)
            sdr.read(4096)
            if any(e.kind == "freq" for e in got):
                break
    finally:
        sdr.close()
    assert [(e.kind, e.value) for e in got if e.kind == "freq"] == [("freq", 101e6)]


# --- TxGroup ---

@pytest.fixture
def tx_pair(tmp_path):
    from pysdrlib.air import Air
    air = Air("tx-group", directory=str(tmp_path))
    radios = [pysdrlib.device("sim", transmit=True) for _ in range(2)]
    for r in radios:
        r.open(air=air, transmit=True)
        r.set_tx_freq(915e6)
        r.set_tx_sample_rate(1e6)
    yield radios
    for r in radios:
        r.close()


def test_a_tx_group_starts_both_at_one_time_and_writes_each(tx_pair):
    import numpy as np

    from pysdrlib.group import TxGroup
    with TxGroup(tx_pair) as g:
        t = g.start(lead=0.3)
        assert all(d.state["tx"] for d in tx_pair) and t > tx_pair[0].get_time()
        assert g.write([np.full(1000, 0.1, np.complex64), np.full(500, 0.2, np.complex64)]) == [1000, 500]
        g.stop(drain=True)
    assert not any(d.state["tx"] for d in tx_pair)


def test_a_tx_group_refuses_what_cant_time_its_start_or_is_hardware(tx_pair, monkeypatch):
    import pysdrlib.group as group
    from pysdrlib.group import TxGroup
    tx_pair[1].caps.timed_tx = False
    with pytest.raises(err.NotSupported, match="timed_tx"):
        TxGroup(tx_pair)
    tx_pair[1].caps.timed_tx = True
    monkeypatch.setattr(group, "_is_hardware", lambda d: True)
    with pytest.raises(err.InvalidValue, match="allow_hardware"):
        TxGroup(tx_pair)


def test_constructing_a_tx_group_transmits_nothing(tx_pair):
    from pysdrlib.group import TxGroup
    TxGroup(tx_pair)
    assert not any(d.state["tx"] for d in tx_pair)


def test_latest_skips_what_queued_up_from_every_radio_alike(pair):
    with RxGroup(pair) as g:
        g.start(lead=0.3)
        first = g.read(10_000)
        import time
        time.sleep(0.3)
        got = g.read(10_000, latest=True)
        ahead = got.meta[0].index - first.meta[0].next_index
    assert got.skipped[0] == got.skipped[1] and got.skipped[0] > 0 and ahead == got.skipped[0]
    assert got.meta[0].index == got.meta[1].index and got.ok


def test_latest_with_nothing_queued_skips_nothing(pair):
    with RxGroup(pair) as g:
        g.start(lead=0.3)
        got = g.read(10_000, latest=True)
        assert got.skipped == (0, 0) and got.ok and len(got.samples[0]) == 10_000


def test_a_started_group_is_tuned_and_started_again_together(pair):
    with RxGroup(pair) as g:
        g.start(lead=0.3)
        g.read(20_000)
        freqs, rates = g.tune(freq=[916e6, 917e6], rate=2e6, lead=0.3)
        assert freqs == [916e6, 917e6] and rates == [2e6, 2e6]
        got = g.read(50_000)
    assert got.ok and got.offsets == [0.0, 0.0] and [m.freq for m in got.meta] == [916e6, 917e6]
    assert [m.rate for m in got.meta] == [2e6, 2e6]


def test_a_group_that_is_not_started_is_only_set(pair):
    g = RxGroup(pair)
    assert g.tune(freq=920e6) == ([920e6, 920e6], [1e6, 1e6])
    assert not pair[0].state["rx"]
    with pytest.raises(err.InvalidValue):
        g.tune(freq=[1e6, 2e6, 3e6])


def test_a_radio_that_refuses_puts_the_others_back(pair):
    g = RxGroup(pair)
    before = [d.get_rx_freq() for d in pair]
    real = pair[1].tune_rx
    pair[1].tune_rx = lambda *a, **k: (_ for _ in ()).throw(err.InvalidValue("refused"))
    try:
        with pytest.raises(err.InvalidValue):
            g.tune(freq=[916e6, 917e6], rate=2e6)
    finally:
        pair[1].tune_rx = real
    assert [d.get_rx_freq() for d in pair] == before and [d.get_rx_sample_rate() for d in pair] == [1e6, 1e6]


def test_a_group_reads_on_a_gain_and_says_what_it_was_received_at(pair):
    with RxGroup(pair) as g:
        g.start(lead=0.3)
        got = g.read(10_000, at_gain=[30.0, 40.0])
        assert [m.gain_db for m in got.meta] == [30.0, 40.0]
        assert all(m.gain_end_db is not None for m in got.meta)
        with pytest.raises(err.InvalidValue):
            g.read(1000, at_gain=[1.0])
