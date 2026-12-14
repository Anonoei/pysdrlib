"""set_rx_gain_mode("track") / ("track-clip"): find_gain kept up to date between reads (pysdrlib.base.track)"""
import numpy as np
import pytest

import pysdrlib
from pysdrlib import clip_fraction, units
from pysdrlib.base import settings, track

SIM = {"tones": [(100e3, -30)], "noise": -100, "gain_ref": 30, "realtime": False, "sample_format": "cf32"}


def test_every_receiver_with_gain_can_track():
    with pysdrlib.open("sim", **SIM) as sdr:
        assert {"track", "track-clip"} <= set(sdr.rx_gain_modes())
        assert sdr.set_rx_gain_mode("track-clip") == "track-clip" and sdr.get_rx_gain_mode() == "track-clip"


def test_it_searches_when_receiving_starts_and_when_a_read_clips(monkeypatch):
    monkeypatch.setattr(settings.track, "CLIP_HOLD", 0.0)   # (reads here come faster than real time)
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6, rx_gain=units.dB(0))
        sdr.set_rx_gain_mode("track-clip")
        sdr.start_rx()
        sdr.read(65536)   # (started: searched after it)
        found = sdr.get_rx_gain_db()
        assert found > 20 and sdr.get_rx_gain_mode() == "track-clip"
        assert clip_fraction(sdr.read(65536)) <= 1e-4
        sdr.configure(tones=[(100e3, -10)])   # 20 dB stronger: it clips
        for _ in range(50):   # (until the stronger tone arrives: the sim queues ahead of the reads)
            if clip_fraction(sdr.read(65536)) > 1e-4:
                break
        else:
            pytest.fail("the stronger tone never arrived")
        x = sdr.read(65536)
        assert sdr.get_rx_gain_db() <= found - 15 and clip_fraction(x) <= 1e-4
        sdr.stop_rx()


def test_a_retune_is_searched_again(monkeypatch):
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        sdr.set_rx_gain_mode("track-clip")
        sdr.start_rx()
        sdr.read(65536)
        asked = []
        find = sdr.find_gain
        monkeypatch.setattr(sdr, "find_gain", lambda **k: (asked.append(k), find(**k))[1])
        sdr.read(65536)
        assert asked == []   # (nothing changed)
        sdr.set_rx_freq(101e6)
        for _ in range(50):   # (until the read that reaches the retune)
            if sdr.read(65536, meta=True)[1].events:
                break
        assert len(asked) == 1 and asked[0]["near"] == {0: pytest.approx(sdr.get_rx_gain_db(), abs=30)}
        sdr.stop_rx()


def test_a_floor_that_moves_and_stays_is_searched_again(monkeypatch):
    monkeypatch.setattr(settings.track, "HOLD", 0.0)
    monkeypatch.setattr(settings.track, "MIN_INTERVAL", 0.0)
    monkeypatch.setattr(settings.track, "FLOOR_EVERY", 0.0)   # (reads here are faster than the radio's)
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        sdr.set_rx_gain_mode("track")
        sdr.start_rx()
        sdr.read(65536)
        sdr.read(65536)   # (the floor after the search)
        asked = []
        find = sdr.find_gain
        monkeypatch.setattr(sdr, "find_gain", lambda **k: (asked.append(k), find(**k))[1])
        sdr.read(65536)
        assert asked == []
        sdr.configure(noise=-80)   # 20 dB more noise
        for _ in range(50):        # (until it arrives, is held and searched: the sim queues ahead of the reads)
            sdr.read(65536)
            if asked:
                break
        assert len(asked) == 1 and asked[0]["goal"] == "snr"
        sdr.stop_rx()


def test_manual_stops_it():
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6, rx_gain=units.dB(0))
        sdr.set_rx_gain_mode("track-clip")
        sdr.set_rx_gain_mode("manual")
        sdr.start_rx()
        sdr.read(65536)
        assert sdr.get_rx_gain_db() == 0
        sdr.stop_rx()


def test_the_tracker_holds_a_moved_floor_before_searching(monkeypatch):
    monkeypatch.setattr(settings.track, "HOLD", 2.0)
    monkeypatch.setattr(settings.track, "MIN_INTERVAL", 5.0)
    rng = np.random.default_rng(0)
    noise = lambda db: (10 ** (db / 20) * (rng.standard_normal(65536) + 1j * rng.standard_normal(65536)) / np.sqrt(2)).astype(np.complex64)
    t = track.Tracker("clip")
    assert t.observe(0.0, noise(-80), False) == "started"
    t.searched(0.0)
    assert t.observe(1.0, noise(-80), False) is None        # the floor after the search
    assert t.observe(2.0, noise(-60), False) is None        # moved: held
    assert t.observe(3.0, noise(-80), False) is None        # back: forgotten
    assert t.observe(4.0, noise(-60), False) is None
    assert t.observe(6.5, noise(-60), False).startswith("the floor moved +20")
    assert t.observe(7.0, noise(-80), True) == "retuned"
    clipping = np.full(65536, 1 + 1j, np.complex64)
    assert t.observe(7.1, clipping, False) == "clipping"
    t.searched(7.2)
    assert t.observe(7.3, clipping, False) is None          # (not again before CLIP_HOLD)


def test_tracking_over_a_server_is_the_clients():
    pytest.importorskip("zmq")
    from pysdrlib.remote import Server
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=30) as server:
        with pysdrlib.open(f"{server.endpoint}/sim", init_kwargs={k: v for k, v in SIM.items() if k != "sample_format"}) as sdr:
            sdr.initialize(freq=100e6, rate=1e6, rx_gain=units.dB(0))
            sdr.set_rx_gain_mode("track-clip")
            assert sdr.get_rx_gain_mode() == "track-clip" and sdr._call("get_rx_gain_mode", channel=0) == "manual"
            sdr.start_rx()
            sdr.read(65536, timeout=10)
            assert sdr.get_rx_gain_db() > 20
            sdr.stop_rx()


def test_a_stream_is_tracked_as_reads_are():
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6, rx_gain=units.dB(0))
        sdr.set_rx_gain_mode("track-clip")
        sdr.start_rx()
        with sdr.stream(65536) as s:
            next(iter(s))
        assert sdr.get_rx_gain_db() > 20
        sdr.stop_rx()


def _gain_events(sdr, reads=40):
    """The "gain" events of the next reads, up to the first read that has any"""
    for _ in range(reads):
        events = [e for e in sdr.read(65536, meta=True, timeout=10)[1].events if e.kind == "gain"]
        if events:
            return [e.value for e in events]
    return []


def test_a_gain_the_tracker_changed_is_an_event():
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6, rx_gain=units.dB(0))
        sdr.set_rx_gain_mode("track-clip")
        sdr.start_rx()
        first = sdr.read(65536, meta=True)[1]   # (read at the old gain: searched after it)
        assert not first.events and sdr.get_rx_gain_db() > 20
        assert _gain_events(sdr, 1) == [sdr.get_rx_gain_db()]
        assert _gain_events(sdr, 3) == []       # (once)
        sdr.find_gain()                         # the same gain again: nothing changed
        assert _gain_events(sdr, 3) == []
        sdr.stop_rx()


def test_a_gain_found_over_a_server_is_an_event(transport):
    pytest.importorskip("zmq")
    from pysdrlib.remote import Server
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=30) as server:
        init = {k: v for k, v in SIM.items() if k != "sample_format"}
        with pysdrlib.open(f"{server.endpoint}/sim", init_kwargs=init, transport=transport) as sdr:
            sdr.initialize(freq=100e6, rate=1e6, rx_gain=units.dB(0))
            sdr.start_rx()
            sdr.read(65536, timeout=10)
            sdr.find_gain()
            assert _gain_events(sdr) == [sdr.get_rx_gain_db()]
            sdr.stop_rx()


def test_read_into_is_tracked_as_reads_are():
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6, rx_gain=units.dB(0))
        sdr.set_rx_gain_mode("track-clip")
        sdr.start_rx()
        sdr.read_into(np.empty(65536, dtype=np.complex64))
        assert sdr.get_rx_gain_db() > 20
        sdr.stop_rx()


@pytest.mark.parametrize("remote", [False, True])
def test_a_tracker_searches_with_the_window_and_headroom_asked(monkeypatch, remote):
    pytest.importorskip("zmq")
    from pysdrlib.remote import Server
    server = Server("tcp://127.0.0.1:0", devices=["sim"], lease=30).start() if remote else None
    try:
        init = {k: v for k, v in SIM.items() if k != "sample_format"}
        sdr = (pysdrlib.open(f"{server.endpoint}/sim", init_kwargs=init) if remote else pysdrlib.open("sim", **SIM))
        with sdr:
            sdr.initialize(freq=100e6, rate=1e6, rx_gain=units.dB(0))
            ceiling = sdr.get_rx_gain_db(), sdr.find_gain(), sdr.get_rx_gain_db()
            asked = []
            find = sdr.find_gain
            monkeypatch.setattr(sdr, "find_gain", lambda **k: (asked.append(k), find(**k))[1])
            sdr.set_rx_gain_mode("track-clip", seconds=0.1, headroom_db=6)
            sdr.start_rx()
            sdr.read(65536, timeout=10)
            assert asked[0]["count"] == 100_000 and asked[0]["headroom_db"] == 6.0
            assert sdr.get_rx_gain_db() <= ceiling[2] - 5
            sdr.stop_rx()
    finally:
        if server:
            server.stop()


@pytest.mark.parametrize("mode, kwargs", [("manual", {"seconds": 0.1}), ("manual", {"headroom_db": 6}),
                                          ("track-clip", {"seconds": 0}), ("track-clip", {"seconds": float("nan")}),
                                          ("track-clip", {"headroom_db": -1})])
def test_what_a_search_cannot_take_is_refused(mode, kwargs):
    with pysdrlib.open("sim", **SIM) as sdr:
        with pytest.raises(pysdrlib.err.InvalidValue):
            sdr.set_rx_gain_mode(mode, **kwargs)
        assert sdr.get_rx_gain_mode() == "manual"


def test_the_radios_own_modes_are_known_before_it_is_opened():
    for name, agc in (("rtl_sdr", True), ("b210", True), ("bladerf", True), ("hackrf", False), ("x310", False)):
        try:
            modes = pysdrlib.capabilities(name).gain_modes["rx"]
        except ImportError:   # (a vendor library not built here)
            continue
        assert ("agc" in modes) is agc, name


def test_the_tracker_looks_at_the_floor_only_so_often(monkeypatch):
    monkeypatch.setattr(settings.track, "FLOOR_EVERY", 0.1)
    looks = []
    monkeypatch.setattr(track._gain, "quiet_floor", lambda x: looks.append(1) or -80.0)
    quiet = np.zeros(65536, np.complex64)
    t = track.Tracker("clip")
    t.searched(0.0)
    for k in range(50):
        assert t.observe(k * 0.01, quiet, False) is None
    assert 4 <= len(looks) <= 6
    assert t.observe(0.491, np.full(65536, 1 + 1j, np.complex64), False) is None   # (CLIP_HOLD, not the floor's wait)
    assert t.observe(0.6, np.full(65536, 1 + 1j, np.complex64), False) == "clipping"
    n = len(looks)
    t.searched(0.6)
    t.observe(0.601, quiet, False)
    assert len(looks) == n + 1                    # at once after a search


def test_an_overload_still_counting_the_search_does_not_start_another():
    """A server's counts come a few times a second: ones from a search's own probes arrive after it"""
    t, x = track.Tracker("clip"), np.zeros(1000, np.complex64)
    assert t.observe(0.0, x, False, 0.0) == "started"
    t.searched(1.0)
    assert t.observe(2.0, x, False, 0.3) is None     # not seen clean since the search
    assert t.observe(2.5, x, False, 0.0) is None
    assert "overload" in t.observe(3.0, x, False, 0.3)
    t.searched(3.0)                                  # still overloaded after it (as at the least gain)
    assert t.observe(4.0, x, False, 0.3) is None
    assert "overload" in t.observe(3.0 + settings.track.MIN_INTERVAL, x, False, 0.3)


def test_bursts_are_not_a_floor_that_moved(monkeypatch):
    for name in ("HOLD", "MIN_INTERVAL", "FLOOR_EVERY"):
        monkeypatch.setattr(settings.track, name, 0.0)   # (reads here are faster than the radio's)
    bursts = [{"offset": 0, "level": -60, "period": 5e-3, "duration": 0.5e-3, "symbol_rate": 2e6 / 1.35}]
    with pysdrlib.open("sim", bursts=bursts, tones=[], noise=-110, gain_ref=30, adc_noise=-80, seed=1, realtime=False,
                       sample_format="cf32") as sdr:
        sdr.initialize(freq=100e6, rate=2e6)
        sdr.set_rx_gain_mode("track")
        sdr.start_rx()
        sdr.read(65536)
        asked = []
        find = sdr.find_gain
        monkeypatch.setattr(sdr, "find_gain", lambda **k: (asked.append(k), find(**k))[1])
        for _ in range(30):
            sdr.read(65536)
        assert asked == []
        sdr.stop_rx()


def test_a_burst_the_search_misses_is_not_clipped_over_and_over(monkeypatch):
    """The search after it found the gain that had just clipped, again and again"""
    monkeypatch.setattr(settings.track, "CLIP_HOLD", 0.0)
    monkeypatch.setattr(settings.track, "DRIFT_DB", 200.0)   # (not by way of the floor)
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        sdr.set_rx_gain_mode("track-clip")
        sdr.start_rx()
        sdr.read(65536)
        found = sdr.get_rx_gain_db()
        clipping = np.ones(65536, np.complex64)
        most = []
        for k in range(3):   # (a read that clips, which the search's own looks don't see)
            sdr._track_read((0,), clipping[None], [sdr.read(65536, meta=True)[1]])
            most.append(sdr.get_rx_gain_db())
        assert most == [found - 6, found - 12, found - 18]
        sdr.read(65536)
        assert sdr.get_rx_gain_db() == found - 18   # (and it stays there)
        sdr.set_rx_freq(101e6, flush=True)
        for _ in range(50):
            if sdr.read(65536, meta=True)[1].events:
                break
        sdr.read(65536)
        assert sdr.get_rx_gain_db() == found   # (a new frequency: the old one's bursts say nothing)
        sdr.stop_rx()


def test_clipping_anywhere_in_a_long_read_counts():
    t, x = track.Tracker("clip"), np.zeros(1 << 20, np.complex64)
    t.observe(0.0, x, False)
    t.searched(0.0)
    x[1000:1020] = 1   # (20 samples at its start: over the share of a look, under that of the whole read)
    assert t.observe(10.0, x, False) == "clipping"


@pytest.mark.parametrize("mode", ["track", "track-clip"])
def test_tracking_leaves_room_over_bursts_without_being_asked(mode):
    bursts = [{"offset": 0, "level": -40, "period": 5e-3, "duration": 1e-3, "symbol_rate": 2e6 / 1.35}]
    with pysdrlib.open("sim", bursts=bursts, tones=[], noise=-150, gain_ref=30, adc_noise=-80, seed=1, realtime=False,
                       sample_format="cf32") as sdr:
        sdr.initialize(freq=100e6, rate=2e6)
        most = sdr.find_gain(headroom_db=0, report=True).gain_db
        sdr.set_rx_gain_mode(mode)
        sdr.start_rx()
        sdr.read(65536)
        assert sdr.get_rx_gain_db() == pytest.approx(most - 6, abs=1)
        sdr.stop_rx()


def test_find_gain_takes_the_length_of_a_look_in_seconds(monkeypatch):
    from pysdrlib.base import gainsearch as capture
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        counts = []
        real = capture.find_gain
        monkeypatch.setattr(capture, "find_gain", lambda dev, channel, count, *a, **k: (counts.append(count), real(dev, channel, count, *a, **k))[1])
        sdr.find_gain(seconds=0.1)
        assert counts == [track.samples(0.1, 1e6)] == [100000]
        with pytest.raises(pysdrlib.err.InvalidValue):
            sdr.find_gain(count=1000, seconds=0.1)
        with pytest.raises(pysdrlib.err.InvalidValue):
            sdr.find_gain(seconds=0)


@pytest.mark.parametrize("mode", ["track", "track-clip"])
def test_initialize_keeps_a_gain_mode(mode):
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6, rx_gain=mode)
        assert sdr.get_rx_gain_mode() == mode


def test_a_search_can_be_left_to_the_program(monkeypatch):
    monkeypatch.setattr(settings.track, "CLIP_HOLD", 0.0)
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6, rx_gain=units.dB(0))
        sdr.set_rx_gain_mode("track-clip", inline=False)
        asked = []
        find = sdr.find_gain
        monkeypatch.setattr(sdr, "find_gain", lambda **k: (asked.append(k), find(**k))[1])
        sdr.start_rx()
        assert sdr.track_due() == {}
        sdr.read(65536)
        assert asked == [] and sdr.get_rx_gain_db() == 0   # (read left it: the gain is as it was)
        assert sdr.track_due() == {0: "started"}
        assert sdr.track_gain(channel=1) == {} and asked == []
        assert sdr.track_gain() == {0: "started"} and len(asked) == 1
        assert sdr.get_rx_gain_db() > 20 and sdr.track_due() == {}
        assert sdr.track_gain() == {}
        sdr.read(65536)
        assert len(asked) == 1   # (nothing changed)
        sdr.configure(tones=[(100e3, -10)])   # 20 dB stronger: it clips, and is due again, not searched
        for _ in range(50):
            sdr.read(65536)
            if sdr.track_due():
                break
        assert sdr.track_due() == {0: "clipping"} and len(asked) == 1
        sdr.track_gain()
        assert len(asked) == 2 and sdr.track_due() == {}
        sdr.stop_rx()


def test_only_a_tracking_mode_is_left_to_the_program():
    with pysdrlib.open("sim", **SIM) as sdr:
        with pytest.raises(pysdrlib.err.InvalidValue):
            sdr.set_rx_gain_mode("manual", inline=False)


def test_one_list_of_gain_words():
    from pysdrlib.base import gainsearch as capture
    assert units.GAIN_SEARCHES == tuple(capture.AUTO) and units.GAIN_MODES == ("agc", *track.MODES)
    for word in units.GAIN_SEARCHES + units.GAIN_MODES:
        assert units.parse_gain(word.upper()) == word
    with pytest.raises(units.UnitError, match="track-clip"):
        units.parse_gain("loud")


def test_set_rx_gain_takes_a_gain_mode():
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        assert sdr.set_rx_gain("track") == "track" and sdr.get_rx_gain_mode() == "track"
        with pytest.raises(pysdrlib.err.InvalidValue):
            sdr.set_rx_gain("track", stage="LNA")


def test_initialize_sets_the_lo_offset_before_it_searches(monkeypatch):
    from pysdrlib.base import gainsearch as capture
    with pysdrlib.open("sim", **SIM) as sdr:
        order, real = [], capture.find_gain
        monkeypatch.setattr(sdr, "set_rx_lo_offset", lambda hz, *a, **k: order.append(("lo", hz)))
        monkeypatch.setattr(capture, "find_gain", lambda dev, channel, count, *a, **k: (order.append(("find", count)), real(dev, channel, count, *a, **k))[1])
        sdr.initialize(freq=100e6, rate=1e6, rx_gain="auto", lo_offset=250e3, gain_seconds=0.1)
        assert order[0] == ("lo", 250e3) and order[1] == ("find", 100000)


def test_initialize_hands_a_modes_search_on():
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6, rx_gain="track", gain_seconds=0.2, headroom_db=3)
        assert sdr._trackers[0].seconds == 0.2 and sdr._trackers[0].headroom_db == 3
        with pytest.raises(pysdrlib.err.InvalidValue):
            sdr.initialize(freq=100e6, rate=1e6, rx_gain=0.5, gain_seconds=0.2)
