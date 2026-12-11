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
