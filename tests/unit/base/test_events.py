"""`Device.on_event` and `Device.events`: what a receive stream reports, on every radio"""
from dataclasses import replace

import pytest

from pysdrlib import err
from pysdrlib.base.stream import RxEvent


def test_a_lost_block_is_an_event(sdr, spec):
    seen = []
    sdr.on_event(seen.append)
    m = _meta(sdr, gaps=((0, 9),))
    sdr._announce(m)
    assert [(e.kind, e.missing, e.channel) for e in seen] == [("loss", 9, 0)] and list(sdr.events) == seen


def test_an_overload_is_an_event_only_over_the_threshold(sdr, spec):
    sdr._announce(_meta(sdr, overload=0.0))
    assert not sdr.events
    sdr._announce(_meta(sdr, overload=0.2))
    assert [(e.kind, e.value) for e in sdr.events] == [("overload", 0.2)]


def test_a_stall_is_an_event_before_it_is_raised(sdr, spec):
    sdr._read_into = lambda *a, **k: (_ for _ in ()).throw(err.StreamStalled("no samples"))
    seen = []
    sdr.on_event(seen.append)
    with pytest.raises(err.StreamStalled):
        sdr.read(100)
    assert [e.kind for e in seen] == ["stall"] and "no samples" in seen[0].detail


def test_off_event_stops_calls_and_a_raising_callback_is_skipped(sdr, spec):
    seen = []
    sdr.on_event(lambda e: 1 / 0)
    sdr.on_event(seen.append)
    sdr._announce(_meta(sdr, gaps=((0, 1),)))
    assert len(seen) == 1
    sdr.off_event(seen.append)
    sdr._announce(_meta(sdr, gaps=((0, 1),)))
    assert len(seen) == 1 and len(sdr.events) == 2
    with pytest.raises(ValueError):
        sdr.off_event(seen.append)


def test_a_lock_change_is_an_event_asked_only_while_listening(sdr, spec, monkeypatch):
    if not sdr.caps.sensors:
        return
    locked = {"ref_locked": True}
    monkeypatch.setattr(type(sdr), "sensors", lambda self, channel=0: dict(locked))
    asked = []
    from pysdrlib.base import settings
    monkeypatch.setattr(settings.events, "LOCK_CHECK", 0.0)
    sdr._announce(_meta(sdr))
    seen = []
    sdr.on_event(seen.append)
    sdr._announce(_meta(sdr))
    locked["ref_locked"] = False
    sdr._announce(_meta(sdr))
    locked["ref_locked"] = True
    sdr._announce(_meta(sdr))
    assert [e.kind for e in seen] == ["unlocked", "locked"]


def _meta(sdr, **changes):
    from pysdrlib.base.stream import RxMeta
    return replace(RxMeta(index=0, count=10, freq=100e6, rate=1e6), **changes)


def test_a_setting_changed_in_a_block_is_an_event_at_its_index(sdr, spec):
    from pysdrlib.base.stream import Event
    seen = []
    sdr.on_event(seen.append)
    sdr._announce(_meta(sdr, index=1000, events=(Event(4, "freq", 101e6), Event(0, "gain", 30.0))))
    assert [(e.kind, e.index, e.value) for e in seen] == [("freq", 1004, 101e6), ("gain", 1000, 30.0)]


def test_kinds_picks_what_a_listener_hears(sdr, spec):
    from pysdrlib.base.stream import Event, SETTING_KINDS
    every, rest = [], []
    sdr.on_event(every.append)
    sdr.on_event(rest.append, kinds={"loss"})
    sdr._announce(_meta(sdr, gaps=((0, 2),), events=(Event(0, "freq", 1e6),)))
    assert [e.kind for e in every] == ["loss", "freq"] and [e.kind for e in rest] == ["loss"]
    assert {"freq", "rate", "gain", "bandwidth", "antenna", "reconnect", "ppm", "clock", "gain_mode", "headroom_db", "lo_offset"} == set(SETTING_KINDS)
    sdr.off_event(rest.append)
    sdr._announce(_meta(sdr, gaps=((0, 2),)))
    assert len(rest) == 1 and len(every) == 3


def test_each_gap_is_its_own_loss_event_placed_after_it(sdr, spec):
    seen = []
    sdr.on_event(seen.append, kinds={"loss"})
    sdr._announce(_meta(sdr, index=1000, count=100, gaps=((0, 5), (20, 7), (60, 3))))
    assert [(e.index, e.missing, e.value) for e in seen] == [(1000, 5, 0), (1000 + 20 + 7, 7, 20), (1000 + 60 + 10, 3, 60)]


def test_underruns_are_events_found_while_writing(sdr, spec, monkeypatch):
    if not sdr.caps.channels.get("tx"):
        return
    from pysdrlib.base import settings
    monkeypatch.setattr(settings.events, "TX_CHECK", 0.0)
    counts = {"underruns": 0, "sent": 100}
    monkeypatch.setattr(type(sdr), "get_tx_stats", lambda self, channel=None: dict(counts))
    seen = []
    sdr.on_event(seen.append, kinds={"underrun"})
    sdr._announce_tx()
    counts.update(underruns=40, sent=5000)
    sdr._announce_tx()
    sdr._announce_tx()       # (nothing new)
    counts["underruns"] = 45
    sdr._announce_tx()
    assert [(e.missing, e.index) for e in seen] == [(40, 5000), (5, 5000)]


def test_a_transmit_stall_is_an_event_before_it_is_raised(sdr, spec):
    if not sdr.caps.channels.get("tx"):
        return
    seen = []
    sdr.on_event(seen.append, kinds={"tx_stall"})
    sdr.set_tx_freq(sdr.caps.default_freq)
    sdr.start_tx()
    try:
        sdr._txstate.write = lambda *a, **k: (_ for _ in ()).throw(err.StreamStalled("queue took nothing"))
        import numpy as np
        with pytest.raises(err.StreamStalled):
            sdr.write(np.zeros(10, np.complex64))
    finally:
        sdr.stop_tx()
    assert [e.kind for e in seen] == ["tx_stall"]
