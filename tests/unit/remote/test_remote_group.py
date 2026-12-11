"""RxGroup over a server: remote simulated radios (wall clock), over the socket and over shared memory"""
import pytest

zmq = pytest.importorskip("zmq")

import pysdrlib
from pysdrlib.group import RxGroup
from pysdrlib.remote import Server


@pytest.fixture
def pair(tmp_path, transport):
    with Server(f"ipc://{tmp_path}/g", devices=["sim", "sim"], lease=0) as s:
        radios = [pysdrlib.device("remote", s.endpoint, "sim", transport=transport) for _ in range(2)]
        for r in radios:
            r.open()
            r.initialize(freq=915e6, rate=1e6)
        yield radios
        for r in radios:
            if r.state["open"]:
                r.close()


def test_a_hosted_simulation_is_not_hardware(pair):
    from pysdrlib import group
    assert not any(group._is_hardware(d) for d in pair)


def test_remote_radios_start_together(pair):
    with RxGroup(pair) as g:
        t = g.start(lead=0.6)
        got = g.read(20_000)
    assert [len(x) for x in got.samples] == [20_000, 20_000]
    assert all(m.hw_time is not None and abs(m.hw_time - t) < 1e-3 for m in got.meta)


def test_status_and_tx_quality_reach_the_hosted_radio(pair):
    assert pair[0].set_tx_quality("clean") == "clean"
    assert pair[0].get_tx_quality() == "clean" and pair[1].get_tx_quality() == "quiet"
    s = pair[0].status()
    assert s["tx_quality"] == "clean" and s["rx_rate"] == 1e6


def test_events_work_on_a_remote_radio(pair):
    from pysdrlib.base.stream import RxMeta
    seen = []
    pair[0].on_event(seen.append)
    pair[0]._announce(RxMeta(index=0, count=10, freq=915e6, rate=1e6, gaps=((0, 4),)))
    assert [(e.kind, e.missing) for e in seen] == [("loss", 4)]


def test_a_remote_asks_about_locks_only_while_someone_listens(pair, monkeypatch):
    from pysdrlib.base import settings
    monkeypatch.setattr(settings.events, "LOCK_CHECK", 0.0)
    r = pair[0]
    r.start_rx()
    try:
        assert r.read(2000, meta=True)[1].ref_locked is None   # (nobody listening: not asked)
        seen = []
        r.on_event(seen.append)
        r.read(2000)
        r.set_locked(ref=False)
        _, m = r.read(2000, meta=True)
        assert m.ref_locked is False and [e.kind for e in seen] == ["unlocked"]
    finally:
        r.stop_rx()
