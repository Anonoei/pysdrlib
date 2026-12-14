"""find_gain(capture=) and sweep(gain=)"""
import numpy as np
import pytest

import pysdrlib
from pysdrlib.base.caps import GainStage
from pysdrlib import clip_fraction, units

SIM = {"tones": [(100e3, -10)], "gain_ref": 30, "realtime": False}


def check(sdr):
    gain, x = sdr.find_gain(capture=5000)
    assert x.shape == (5000,) and gain == sdr.get_rx_gain() and clip_fraction(x) <= 1e-4
    assert np.abs(x).max() > 0.5   # not just any low gain


def test_the_capture_is_at_the_gain_returned():
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        check(sdr)
        assert not sdr.state["rx"]


def test_over_a_server():
    pytest.importorskip("zmq")
    from pysdrlib.remote import Server
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=30) as server:
        with pysdrlib.open(f"{server.endpoint}/sim", init_kwargs={**SIM, "realtime": True}) as sdr:
            sdr.initialize(freq=100e6, rate=1e6)
            check(sdr)


def test_sweep_says_each_steps_gain():
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(rate=1e6)
        auto = [m.gain_db for _, _, m in sdr.sweep([100e6, 101e6], count=1000, gain="auto", meta=True)]
        assert all(g is not None for g in auto)
        fixed = [m.gain_db for _, _, m in sdr.sweep([100e6], count=1000, gain=units.dB(20), meta=True)]
        assert fixed == [20]


# --- goal="snr": the noise knee, distortion and DC (on a sim with a receiver's flaws) --- #
from pysdrlib.base import gain as gains

# front-end noise (-110 dBFS at 30 dB) meets the ADC's (-80) at 60 dB of gain: the knee (6 dB past) is at 66
FLAWED = {"tones": [(100e3, -60), (130e3, -60)], "noise": -110, "gain_ref": 30, "adc_noise": -80, "seed": 1,
          "realtime": False, "sample_format": "cf32"}


def snr(x):
    """The tone at 100 kHz (of 1 MS/s) over the noise floor, per bin"""
    p = gains.psd(x)
    return p[len(p) // 2 + round(100e3 / 1e6 * len(p))] - gains.noise_floor(p)


def test_the_knee_of_a_modelled_floor():
    g = np.arange(0, 61, 10.0)
    floor = 10 * np.log10(10 ** (-80 / 10) + 10 ** ((g - 110) / 10))
    knee, post, pre, slope = gains.noise_knee(g, floor)
    assert knee == pytest.approx(36, abs=0.1) and post == pytest.approx(-80, abs=0.1) and slope == 0
    assert gains.snr_loss(knee, post, pre) == pytest.approx(0.97, abs=0.01)
    # a radio whose own floor rises 0.3 dB/dB (a B210 at 98 MHz, measured): its SNR stops growing near 39 dB, not 28
    b210 = gains.noise_knee([0, 11, 23, 34, 45, 57, 68], [-99.4, -95.3, -91.4, -85.7, -75.0, -63.8, -52.4])
    assert b210[0] == pytest.approx(39, abs=1.5) and b210[3] == pytest.approx(0.3, abs=0.1)
    assert gains.noise_knee(g, np.full(len(g), -80.0))[0] == np.inf   # the floor never rises: more gain is all SNR
    assert gains.noise_knee(g, g - 110)[0] < g[0]                      # it rises 1 dB/dB: the least gain is enough


def test_distortion_is_what_grows_faster_than_the_gain():
    low, high = np.full(1024, -100.0), np.full(1024, -97.0)   # the floor grew 3 dB with 3 dB of gain
    low[600], high[600] = -40.0, -37.0     # a signal: 1 dB/dB
    low[700], high[700] = -70.0, -61.0     # a third-order product: 3 dB/dB
    low[512], high[512] = -40.0, -31.0     # at DC: left out
    assert gains.nonlinear_bins(low, high, 3.0).tolist() == [700]
    assert gains.nonlinear_bins(low, high, 3.0, scatter_db=5.0).tolist() == []   # within what a bin does by itself
    assert gains.dc_level(high) == pytest.approx(66.0)


def test_a_report_survives_json():
    r = gains.GainReport(0.5, 51.0, 80.0, np.inf, {50.0: -100.0}, 0.0, [1e3], 12.0)
    assert gains.GainReport.from_dict(r.to_dict()) == r


def test_snr_goal_stops_at_the_knee_with_the_snr_of_the_most_gain():
    with pysdrlib.open("sim", **FLAWED) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        most, x_most = sdr.find_gain(capture=65536)
        r, x = sdr.find_gain(goal="snr", report=True, capture=65536)
        assert r.knee_db == pytest.approx(66, abs=2)
        assert r.gain_db == pytest.approx(66, abs=2) and r.gain_db < r.clip_db - 8
        assert r.gain == sdr.get_rx_gain() and r.gain < most
        assert r.snr_loss_db < 1.5 and snr(x) > snr(x_most) - 1.5
        assert not r.nonlinear_hz and len(r.floor_db) >= 5


def qpsk_bursts(on, every):
    """Bursts filling FLAWED's band at 2 MS/s"""
    return [{"offset": 0, "level": -60, "period": every, "duration": on, "symbol_rate": 2e6 / 1.35}]


@pytest.mark.parametrize("on, every", [(0.5e-3, 10e-3), (0.5e-3, 5e-3), (1e-3, 2e-3), (0.8e-3, 1e-3)])
def test_frequent_bursts_are_not_taken_for_the_noise_floor(on, every):
    """Every eighth of a read held one, so the floor was the bursts': 20-32 dB where 66 is right, losing them 39 dB"""
    with pysdrlib.open("sim", **{**FLAWED, "tones": [], "bursts": qpsk_bursts(on, every)}) as sdr:
        sdr.initialize(freq=100e6, rate=2e6)
        sdr.set_rx_gain("auto")
        assert sdr.get_rx_gain_db() == pytest.approx(66, abs=2)


def bursts_found(rate, level, duration, period, **kw):
    """The gain report where only bursts filling the band are there to find"""
    bursts = [{"offset": 0, "level": level, "period": period, "duration": duration, "symbol_rate": 0.8 * rate}]
    with pysdrlib.open("sim", **{**FLAWED, "tones": [], "bursts": bursts}) as sdr:
        sdr.initialize(freq=100e6, rate=rate)
        return sdr.find_gain(report=True, **kw)


def test_short_gaps_are_not_taken_for_the_noise_floor():
    assert bursts_found(20e6, -60, 200e-6, 216e-6, goal="snr").gain_db == pytest.approx(66, abs=2)   # gaps of 320 samples


def test_bursts_longer_than_a_look_are_not_taken_for_the_noise_floor():
    """Each gain of the search is read in a burst or between two, and the search reads again with longer looks. Not every
    time: a search that happens to run wholly inside one burst sees a signal that is always there (1 in 12 starts here)"""
    found = [bursts_found(2e6, -60, 0.2, 0.3, goal="snr").gain_db for _ in range(6)]
    assert sum(g == pytest.approx(66, abs=2) for g in found) >= 4, found


def test_floors_are_torn_only_where_one_signal_cant_give_them():
    from pysdrlib.base.gainsearch import _torn
    assert not _torn({0: -101.0, 8: -98.0, 17: -91.0, 25: -83.0, 33: -75.0, 42: -65.6, 50: -50.8})   # (a B210 near its limit: 6.8 dB over)
    assert not _torn({0: -90.0, 20: -90.0, 40: -90.0})        # (all front end noise: the floor doesn't move)
    assert _torn({0: -60.0, 20: -90.0})                       # lower at a higher gain
    assert _torn({0: -100.0, 20: -60.0})                      # 20 dB more than the gain
    assert not _torn({0: -100.0})


@pytest.mark.parametrize("goal", ["clip", "snr"])
def test_a_burst_of_ten_samples_clipping_is_seen(goal):
    """0.005% of a look of 0.1 s: under `max_clip`, it passed at every gain"""
    r = bursts_found(2e6, -30, 5e-6, 50e-3, goal=goal, count=200_000)
    assert r.gain_db <= 60


def test_a_cluster_of_clipped_samples_counts_however_long_the_look():
    x = np.zeros(1 << 16, np.complex64)
    x[1000::5000] = 1.0   # 13 samples, each alone
    assert gains.clip_share(x) == clip_fraction(x) > 0
    x[:] = 0
    x[500:507] = 1.0
    assert gains.clip_share(x) == clip_fraction(x)
    x[507] = 1.0j
    assert gains.clip_share(x) == 8 / 64   # (settings.gain's CLUSTER of CLUSTER_SPAN)
    assert gains.clip_share(np.stack([x, np.zeros_like(x)])).tolist() == [8 / 64, 0.0]
    x[:] = 1.0
    assert gains.clip_share(x) == 1.0 and gains.clip_share(x[:0]) == 0.0


def test_snr_goal_leaves_room_over_a_signal_that_comes_and_goes():
    """Where the ADC's noise would have it take everything: not for bursts, as the next may be stronger"""
    kw = {**FLAWED, "tones": [], "noise": -150}
    bursts = qpsk_bursts(1e-3, 5e-3)
    bursts[0]["level"] = -40
    for found_in, margin in (({"tones": [(100e3, -40)]}, 0), ({"bursts": bursts}, 6)):
        with pysdrlib.open("sim", **{**kw, **found_in}) as sdr:
            sdr.initialize(freq=100e6, rate=2e6)
            for goal in ("snr", "clip"):
                r = sdr.find_gain(goal=goal, report=True)
                assert r.gain_db == pytest.approx(r.clip_db - margin, abs=1), goal
            for word in ("auto", "auto-clip"):
                sdr.set_rx_gain(word)
                assert sdr.get_rx_gain_db() == pytest.approx(r.clip_db - margin, abs=1), word
            for headroom in (0, 12):   # (said: exactly that)
                r = sdr.find_gain(report=True, headroom_db=headroom)
                assert r.gain_db == pytest.approx(r.clip_db - headroom, abs=1)


def test_a_steady_signal_keeps_every_frame_and_bursts_leave_the_gaps():
    rng = np.random.default_rng(0)
    noise = (0.01 * (rng.standard_normal(1 << 17) + 1j * rng.standard_normal(1 << 17))).astype(np.complex64)
    assert len(gains.quiet_frames(noise)) == len(noise)
    x = noise.copy()
    for at in range(0, len(x), 4096):   # (half of it, 20 dB up: gaps of two frames)
        x[at:at + 2048] *= 10
    quiet = gains.quiet_frames(x)
    assert len(quiet) == len(x) // 2 and gains.burst_db(noise) < 2 and gains.burst_db(x) > 18 and gains.quiet_floor(x) == pytest.approx(gains.quiet_floor(noise), abs=0.5)
    assert np.mean(gains.quiet_psd(x)) == pytest.approx(np.mean(gains.quiet_psd(noise)), abs=1.5)


def test_snr_goal_steps_down_out_of_distortion():
    # IM3 = 3 (g - 90) dBFS at 130+30 and 100-30 kHz: well over the floor at the knee, under it ~8 dB lower
    with pysdrlib.open("sim", **FLAWED, oip3=0) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        r = sdr.find_gain(goal="snr", report=True)
        assert r.gain_db < r.knee_db - 3 and not r.nonlinear_hz
        sdr.set_rx_gain(units.dB(r.clip_db), flush=True)
        sdr.start_rx()
        at_most, below = gains.psd(sdr.read(65536)), None
        sdr.set_rx_gain(units.dB(r.clip_db - 3), flush=True)
        below = gains.psd(sdr.read(65536))
        sdr.stop_rx()
        hz = (gains.nonlinear_bins(below, at_most, 3.0) - 512) * 1e6 / 1024
        assert any(abs(f - 160e3) < 2e3 for f in hz) and any(abs(f - 70e3) < 2e3 for f in hz)


def test_a_burst_is_not_distortion():
    """A burst in one read and not the next grows more than the gain between them: two pairs of reads tell them apart"""
    bursts = [{"offset": 200e3, "level": -45, "period": 0.2, "duration": 0.04, "symbol_rate": 10e3}]
    with pysdrlib.open("sim", **FLAWED, bursts=bursts) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        r = sdr.find_gain(goal="snr", report=True)
        assert r.gain_db == pytest.approx(66, abs=3) and not r.nonlinear_hz


def test_dc_and_lo_leakage_dont_move_the_snr_gain():
    with pysdrlib.open("sim", **FLAWED) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        clean = sdr.find_gain(goal="snr", report=True)
        sdr.configure(dc=0.01 + 0.005j, lo_leak=-75)
        leaky = sdr.find_gain(goal="snr", report=True)
        assert leaky.gain_db == pytest.approx(clean.gain_db, abs=2)
        assert leaky.dc_db > 20 > clean.dc_db


def test_snr_goal_on_a_radio_its_adc_limits_takes_the_most():
    with pysdrlib.open("sim", **{**FLAWED, "noise": None}) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        r = sdr.find_gain(goal="snr", report=True)
        assert r.knee_db == np.inf and r.gain_db == sdr.find_gain(report=True).gain_db
        assert r.snr_loss_db is None   # (unknown: more gain would be all SNR)


def test_auto_is_the_gain_for_snr_and_auto_clip_the_most_that_does_not_clip():
    assert units.parse_gain("auto") == "auto" and units.parse_gain("auto-clip") == "auto-clip"
    with pytest.raises(ValueError):
        units.parse_gain("auto-snr")
    with pysdrlib.open("sim", **FLAWED) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        sdr.set_rx_gain("auto")
        assert sdr.get_rx_gain_db() == pytest.approx(66, abs=2)
        steps = [m.gain_db for _, _, m in sdr.sweep([100e6], count=1000, gain="auto", meta=True)]
        assert steps[0] == pytest.approx(66, abs=2)
        sdr.set_rx_gain("auto-clip")
        most = sdr.get_rx_gain_db()
        assert most > 70 and most == sdr.find_gain(report=True).gain_db
        with pytest.raises(pysdrlib.err.InvalidValue):
            sdr.find_gain(goal="loud")


def test_snr_report_over_a_server():
    pytest.importorskip("zmq")
    from pysdrlib.remote import Server
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=30) as server:
        flawed = {k: v for k, v in FLAWED.items() if k != "sample_format"}   # (int8: its own floor, so another knee)
        with pysdrlib.open(f"{server.endpoint}/sim", init_kwargs={**flawed, "realtime": True}) as sdr:
            sdr.initialize(freq=100e6, rate=1e6)
            r = sdr.find_gain(goal="snr", report=True, count=16384)
            assert isinstance(r, gains.GainReport) and r.floor_db and r.knee_db is not None
            assert r.gain == pytest.approx(sdr.get_rx_gain()) and r.gain_db <= r.clip_db


# --- the strongest signals' SNR, and the split of the gain between stages --- #
def test_the_plateau_is_where_snr_comes_within_reach_of_its_best():
    # SNR that grows 1 dB/dB to a knee at 20 dB and holds at 30: within 1 dB of it from 25.9 dB, read through a
    # measurement's +-1 dB (a single read's best would be 31, and its plateau wherever 30 fell)
    g = np.arange(0, 61, 10.0)
    snr = 30 - 10 * np.log10(1 + 10 ** ((20 - g) / 10)) + np.array([1, -1, 1, -1, 1, -1, 1]) * 0.8
    assert gains.plateau(g, snr, 1.0) == pytest.approx(25.9, abs=1.5)
    # past its best, the SNR falls (compression, clipping): not the curve, and left out of the fit
    assert gains.plateau(g, np.r_[snr[:-2], 20, 10], 1.0) == pytest.approx(25.9, abs=1.5)
    # still growing at the most gain measured: that is the plateau (the ceiling is the limit)
    assert gains.plateau(g, g - 5, 1.0) == 60
    # a shape the model doesn't fit: read off between the gains measured
    assert gains.plateau([0, 10, 20, 30], [0, 0, 30, 30], 1.0) == pytest.approx(19.67, abs=0.01)
    assert gains.plateau([0, 10], [9, 9.5], 1.5) == 0


def test_signal_bins_are_the_strongest_over_the_floor_but_dc():
    p = np.full(1024, -100.0)
    p[[100, 200, 300]] = [-50.0, -40.0, -90.0]
    p[512] = -10.0   # DC
    assert gains.signal_bins(p, -100.0).tolist() == [200, 100]


def test_a_report_has_the_signals_snr():
    with pysdrlib.open("sim", **FLAWED) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        r = sdr.find_gain(goal="snr", report=True)
        snr = list(r.signal_db.values())
        assert len(snr) >= 5 and snr[-1] > snr[0] + 20   # the tones rise out of the ADC's noise
        assert r.stages_db and sum(r.stages_db.values()) == r.gain_db and r.split_db == 0.0   # (the sim: any split)


def test_splits_of_a_total_across_stages():
    HackRF = pytest.importorskip("pysdrlib.hackrf", exc_type=ImportError).HackRF   # (its extension built)
    splits = gains.splits_near(HackRF.CAPS.gains["rx"], 36, most=20)
    assert {"RF": 0, "IF": 16, "BB": 20} in splits and {"RF": 11, "IF": 24, "BB": 0} in splits
    assert all(abs(sum(s.values()) - 36) <= 1 for s in splits)
    fronts = [s["RF"] + s["IF"] for s in splits]
    assert fronts == sorted(fronts)
    assert gains.splits_near({"PGA": HackRF.CAPS.gains["rx"]["BB"]}, 36) == []


class Staged:
    """A radio of two stages with noise between them: gain in the first lowers the noise for a total"""
    def __init__(self, own, step_a=10):
        self.gains = dict(own)
        self.step_a = step_a
        self.rng = np.random.default_rng(0)
    def rx_gain_stages(self, ch):
        from pysdrlib.base.caps import GainStage
        return {"A": GainStage(self.step_a, 0, 30), "B": GainStage(1, 0, 40)}
    def get_rx_gains_db(self, channel=0):
        return dict(self.gains)
    def set_rx_gain_db(self, db, stage, channel=0, flush=False):
        self.gains[stage] = db
    def look(self, n):
        a, b = self.gains["A"], self.gains["B"]
        front = 10 ** ((a + b - 90) / 20)      # noise from the antenna, through both
        between = 10 ** ((b - 70) / 20)        # noise added after A, through B only
        sigma = np.sqrt((front ** 2 + between ** 2 + 1e-9) / 2)
        return np.atleast_2d(sigma * (self.rng.standard_normal(n) + 1j * self.rng.standard_normal(n))).astype(np.complex64)


def over(x):
    """What `find_gain` hands `best_split`: each channel's share clipping"""
    return pysdrlib.base.gain.clip_share(x, 0.98)

def test_the_quietest_split_moves_gain_forward():
    from pysdrlib.base import gainsearch as capture
    dev = Staged({"A": 0, "B": 40})
    reports = {0: gains.GainReport(0, 0, 40)}
    found = capture.best_split(dev, (0,), dev.look, 65536, 1e-4, over, reports)
    split, total, _ = found[0]
    assert split["A"] == 30 and total == 40 and reports[0].split_db > 10


def test_a_split_within_the_tolerance_stays_the_radios():
    from pysdrlib.base import gainsearch as capture
    dev = Staged({"A": 30, "B": 10})   # already the quietest
    reports = {0: gains.GainReport(0, 0, 40)}
    assert capture.best_split(dev, (0,), dev.look, 65536, 1e-4, over, reports) == {}
    assert reports[0].split_db == 0.0


def test_a_split_that_adds_gain_is_not_quieter():
    from pysdrlib.base import gainsearch as capture
    dev = Staged({"A": 0, "B": 39})   # the total can only be made as 39 or more: 40 (A 0 + B 40) must not win
    dev.look = lambda n, s=dev: np.atleast_2d((1e-3 * (s.rng.standard_normal(n) + 1j * s.rng.standard_normal(n)))
                                              .astype(np.complex64))   # noise after every stage: no split helps
    reports = {0: gains.GainReport(0, 0, 39)}
    found = capture.best_split(dev, (0,), dev.look, 65536, 1e-4, over, reports)
    assert all(sum(split.values()) <= 39 for split, _, _ in found.values())


def test_the_radios_split_making_less_than_asked_does_not_hide_the_quieter_ones():
    """A HackRF's own split of 55 dB makes 54: splits making 55 were read, then not compared, and the amp stayed off"""
    from pysdrlib.base import gainsearch as capture
    dev = Staged({"A": 0, "B": 39})
    reports = {0: gains.GainReport(0, 0, 40)}
    found = capture.best_split(dev, (0,), dev.look, 65536, 1e-4, over, reports)
    split, total, _ = found[0]
    assert split["A"] == 30 and total == 39 and reports[0].split_db > 10


def test_the_most_gain_in_front_clipping_leaves_the_others_to_try():
    from pysdrlib.base import gainsearch as capture
    dev = Staged({"A": 0, "B": 40})
    look = lambda n: np.ones((1, n), np.complex64) if dev.gains["A"] == 30 else dev.look(n)
    reports = {0: gains.GainReport(0, 0, 40)}
    found = capture.best_split(dev, (0,), look, 65536, 1e-4, over, reports)
    assert found[0][0]["A"] == 20


def test_a_stage_that_gives_more_than_it_says_is_judged_by_the_signals():
    """A HackRF's 11 dB amplifier gives about 14: by the nominal gain it looked noisier than leaving it off"""
    from pysdrlib.base import gainsearch as capture
    dev = Staged({"A": 0, "B": 40})

    def look(n):
        a = dev.gains["A"] * 1.4   # (what A really gives: 14 dB of its 10)
        b = dev.gains["B"]
        sigma = np.sqrt((10 ** ((a + b - 80) / 10) + 10 ** ((b - 80) / 10)) / 2)
        noise = sigma * (dev.rng.standard_normal(n) + 1j * dev.rng.standard_normal(n))
        tones = sum(np.exp(2j * np.pi * f * np.arange(n)) for f in (0.1, 0.2, -0.3))
        return np.atleast_2d(noise + 10 ** ((a + b - 60) / 20) * tones).astype(np.complex64)

    dev.rx_gain_stages = lambda ch: {"A": GainStage(10, 0, 10), "B": GainStage(1, 0, 40)}
    reports = {0: gains.GainReport(0, 0, 40)}
    found = capture.best_split(dev, (0,), look, 65536, 1e-4, over, reports)
    # (10 dB more in A: 1.2 dB noisier by the nominal gain, 2.8 dB better SNR where it gives 14)
    assert found[0][0]["A"] == 10


def test_a_split_that_wins_only_once_is_not_taken():
    """Traffic that comes and goes between reads looks like a quieter split, once"""
    from pysdrlib.base import gainsearch as capture
    dev = Staged({"A": 30, "B": 10})   # already the quietest
    reads = []
    look = lambda n: (reads.append(n), dev.look(n) * (4 if len(reads) == 1 else 1))[1]   # (the own: louder, once)
    reports = {0: gains.GainReport(0, 0, 40)}
    assert capture.best_split(dev, (0,), look, 65536, 1e-4, over, reports) == {}
    assert reports[0].split_db == 0.0


def test_the_split_search_bisects():
    """Twelve candidates, in order of gain in front: the ends, then a bisection (the noise falls, then holds)"""
    from pysdrlib.base import gainsearch as capture
    dev = Staged({"A": 0, "B": 40}, step_a=2)
    reads = []
    look = lambda n: (reads.append(n), dev.look(n))[1]
    reports = {0: gains.GainReport(0, 0, 40)}
    found = capture.best_split(dev, (0,), look, 65536, 1e-4, over, reports)
    # (A 30 is the quietest; 28 and 26 are within 0.5 dB of it, with less gain in front)
    assert 26 <= found[0][0]["A"] <= 30 and len(reads) <= 9   # (the last two: the winner and the own, again)


def test_every_hackrf_total_is_tried_with_the_amp_on_and_off():
    HackRF = pytest.importorskip("pysdrlib.hackrf", exc_type=ImportError).HackRF   # (its extension built)
    stages = HackRF.CAPS.gains["rx"]
    for total in range(12, 100, 4):
        amp = {s["RF"] for s in gains.splits_near(stages, total, 12)}
        assert amp == {0, 11}, total


# --- the radio's own spurs, compression, where the search starts --- #
def test_fixed_bins_are_spurs_that_dont_grow_with_the_gain():
    low, high = np.full(1024, -100.0), np.full(1024, -88.0)   # 12 dB of gain
    low[300], high[300] = -60.0, -60.5    # the radio's own (after the gain)
    low[600], high[600] = -60.0, -48.0    # a signal
    low[512], high[512] = -60.0, -60.0    # DC: left out
    assert gains.fixed_bins(low, high, 12.0).tolist() == [300]


def test_compression_is_how_much_less_than_the_gain_signals_grow():
    low, high = np.full(1024, -100.0), np.full(1024, -94.0)
    low[[100, 200, 300]], high[[100, 200, 300]] = -40.0, -36.5    # 6 dB of gain, 3.5 dB more signal
    assert gains.compression(low, high, 6.0, [100, 200, 300]) == pytest.approx(2.5)
    assert gains.compression(low, high, 6.0, [100, 200]) is None   # too few to tell


def test_the_sims_front_end_compresses_by_1_db_at_p1db():
    with pysdrlib.open("sim", tones=[(100e3, -60)], gain_ref=30, p1db=-21, realtime=False, sample_format="cf32") as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        sdr.start_rx()
        level = {}
        for g in (40, 70):   # the tone in at -50 dBFS (linear), and at -20 (out 1 dB under it: -21)
            sdr.set_rx_gain(units.dB(g), flush=True)
            level[g] = gains.psd(sdr.read(65536)).max()
        sdr.stop_rx()
    assert level[70] - level[40] == pytest.approx(30 - 1, abs=0.2)


def test_snr_goal_stops_short_of_compression():
    """A front end that compresses saturates short of full scale: it never clips, so only the signal's growth shows it"""
    with pysdrlib.open("sim", **{**FLAWED, "tones": [(100e3, -60)]}, p1db=-25) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        r = sdr.find_gain(goal="snr", report=True)
        assert r.gain_db < r.clip_db - 20 and r.compression_db < 1.5
        sdr.start_rx()   # a step above, it compresses
        at = {}
        for g in (r.gain_db, r.gain_db + 6):
            sdr.set_rx_gain(units.dB(g), flush=True)
            at[g] = gains.psd(sdr.read(65536)).max()
        sdr.stop_rx()
        assert at[r.gain_db + 6] - at[r.gain_db] < 6 - 1


def test_the_radios_own_spurs_are_reported_and_dont_move_the_gain():
    with pysdrlib.open("sim", **FLAWED) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        clean = sdr.find_gain(goal="snr", report=True)
        sdr.configure(spurs=[(250e3, -75), (-180e3, -85)])
        spurs = sdr.find_gain(goal="snr", report=True)
    assert clean.spurs_hz == []
    assert sorted(round(f / 1e3) for f in spurs.spurs_hz) == [-180, 250]
    assert spurs.gain_db == pytest.approx(clean.gain_db, abs=2)


def test_dc_that_gain_doesnt_remove_is_named_in_the_log(caplog):
    import logging
    with pysdrlib.open("sim", **FLAWED, dc=0.01) as sdr, caplog.at_level(logging.INFO):
        sdr.initialize(freq=100e6, rate=1e6)
        sdr.find_gain(goal="snr")
        assert "dc_correction" in caplog.text
        caplog.clear()
        sdr.dc_correction = True
        sdr.find_gain(goal="snr")
        assert "dc_correction" not in caplog.text


def test_a_report_from_a_newer_server_keeps_what_it_knows():
    d = gains.GainReport(0.5, 51.0, 80.0).to_dict()
    assert gains.GainReport.from_dict({**d, "something_new": 1}) == gains.GainReport(0.5, 51.0, 80.0)


def counting(sdr):
    """Count `sdr`'s reads: {"reads": n}"""
    n = {"reads": 0}
    read = sdr.read
    def counted(*a, **k):
        n["reads"] += 1
        return read(*a, **k)
    sdr.read = counted
    return n


def test_near_starts_the_search_there():
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        n = counting(sdr)
        full = sdr.find_gain(report=True).clip_db
        from_top = n["reads"]
        for near in (full, full - 20, 0, 1000, -5):
            n["reads"] = 0
            assert sdr.find_gain(report=True, near=near).clip_db == full, near
            if near == full:
                assert n["reads"] < from_top


def test_a_sweep_starts_each_search_from_the_last_gain(monkeypatch):
    with pysdrlib.open("sim", **SIM) as sdr:
        sdr.initialize(rate=1e6)
        asked = []
        find = sdr.find_gain
        monkeypatch.setattr(sdr, "find_gain", lambda **k: (asked.append(k.get("near")), find(**k))[1])
        list(sdr.sweep([100e6, 101e6, 102e6], count=1000, gain="auto"))
        assert asked[0] is None and all(n is not None for n in asked[1:])


def test_near_over_a_server_and_one_older_than_it(monkeypatch):
    pytest.importorskip("zmq")
    from pysdrlib.base.device import Device
    from pysdrlib.remote import Server
    from pysdrlib.sim.sim import Sim
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=30) as server:
        with pysdrlib.open(f"{server.endpoint}/sim", init_kwargs={**SIM, "realtime": True}) as sdr:
            sdr.initialize(freq=100e6, rate=1e6)
            full = sdr.find_gain(report=True).clip_db
            assert sdr.find_gain(report=True, near=full - 10).clip_db == full
            assert sdr.find_gain(channel=[0], report=True, near={0: full})[0].clip_db == full

            def older(self, channel=0, count=65536, max_clip=1e-4, clip_level=0.98, headroom_db=0.0, confirm=None,
                      timeout=None, skip=0, capture=None, goal="clip", report=False, knee_margin_db=6.0):
                return Device.find_gain(self, channel, count, max_clip, clip_level, headroom_db, confirm, timeout, skip,
                                        capture, goal, report, knee_margin_db)
            monkeypatch.setattr(Sim, "find_gain", older)
            assert sdr.find_gain(report=True, near=full).clip_db == full   # (it starts from the top instead)


def test_a_floor_that_is_all_front_end_noise_takes_two_steps_over_the_least():
    """The front end's noise over the ADC's at every gain: the knee is below the ladder (-inf), but nothing measured
    shows the least gain is enough (a radio's noise figure worsens at its least gains), so two steps (12 dB) above it"""
    with pysdrlib.open("sim", **{**FLAWED, "tones": [], "noise": -60, "adc_noise": -110}) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        r = sdr.find_gain(goal="snr", report=True)
        assert r.knee_db < min(r.floor_db) and 12 <= r.gain_db <= 14


def test_a_floor_that_compresses_at_the_top_is_left_out_of_the_knee():
    """A band one signal fills: its floor is the signal, and compressing, it stops rising, which the fit would read as
    noise after the gain (no knee). Those steps are left out, and cap the gain"""
    with pysdrlib.open("sim", **{**FLAWED, "tones": [], "noise": -70}, p1db=-30) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        r = sdr.find_gain(goal="snr", report=True)
        assert r.knee_db == pytest.approx(26, abs=3) and r.gain_db < r.clip_db - 30 and r.compression_db > 5


def test_the_knee_of_a_band_one_signal_fills():
    # a B210 on an LTE carrier at 885 MHz (measured): the floor is the carrier, rising 0.7-1 dB/dB. Its PSS SNR (RPPS)
    # holds from 12 dB up; a post-gain noise allowed to rise 0.75 dB/dB fitted the knee at 53
    b210 = gains.noise_knee([0, 9, 18, 27, 37, 46, 54], [-97.6, -91.3, -82.6, -75.9, -66.9, -58.5, -51.0])
    assert b210[0] < 30 and b210[3] <= gains.settings.gain.MAX_SLOPE
