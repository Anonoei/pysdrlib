"""find_gain(capture=) and sweep(gain=)"""
import numpy as np
import pytest

import pysdrlib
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


def test_auto_snr_is_a_gain():
    assert units.parse_gain("auto-snr") == "auto-snr"
    with pysdrlib.open("sim", **FLAWED) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        sdr.set_rx_gain("auto-snr")
        assert sdr.get_rx_gain_db() == pytest.approx(66, abs=2)
        steps = [m.gain_db for _, _, m in sdr.sweep([100e6], count=1000, gain="auto-snr", meta=True)]
        assert steps[0] == pytest.approx(66, abs=2)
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
    assert gains.plateau([0, 10, 20, 30], [5, 15, 24, 25], 1.5) == pytest.approx(19.44, abs=0.01)   # (23.5 is 8.5/9 of 10 to 20)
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
    from pysdrlib.hackrf.hackrf import HackRF
    splits = gains.splits_near(HackRF.CAPS.gains["rx"], 36, most=20)
    assert {"RF": 0, "IF": 16, "BB": 20} in splits and {"RF": 11, "IF": 24, "BB": 0} in splits
    assert all(abs(sum(s.values()) - 36) <= 1 for s in splits)
    fronts = [s["RF"] + s["IF"] for s in splits]
    assert fronts == sorted(fronts)
    assert gains.splits_near({"PGA": HackRF.CAPS.gains["rx"]["BB"]}, 36) == []


class Staged:
    """A radio of two stages with noise between them: gain in the first lowers the noise for a total"""
    def __init__(self, own):
        self.gains = dict(own)
        self.rng = np.random.default_rng(0)
    def rx_gain_stages(self, ch):
        from pysdrlib.base.caps import GainStage
        return {"A": GainStage(10, 0, 30), "B": GainStage(1, 0, 40)}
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


def test_the_quietest_split_moves_gain_forward():
    from pysdrlib.base import capture
    dev = Staged({"A": 0, "B": 40})
    reports = {0: gains.GainReport(0, 0, 40)}
    found = capture.best_split(dev, (0,), {0: 40}, dev.look, 65536, 1e-4, 0.98, reports)
    split, total, _ = found[0]
    assert split["A"] == 30 and total == 40 and reports[0].split_db > 10


def test_a_split_within_the_tolerance_stays_the_radios():
    from pysdrlib.base import capture
    dev = Staged({"A": 30, "B": 10})   # already the quietest
    reports = {0: gains.GainReport(0, 0, 40)}
    assert capture.best_split(dev, (0,), {0: 40}, dev.look, 65536, 1e-4, 0.98, reports) == {}
    assert reports[0].split_db == 0.0


def test_a_split_that_adds_gain_is_not_quieter():
    from pysdrlib.base import capture
    dev = Staged({"A": 0, "B": 39})   # the total can only be made as 39 or more: 40 (A 0 + B 40) must not win
    dev.look = lambda n, s=dev: np.atleast_2d((1e-3 * (s.rng.standard_normal(n) + 1j * s.rng.standard_normal(n)))
                                              .astype(np.complex64))   # noise after every stage: no split helps
    reports = {0: gains.GainReport(0, 0, 39)}
    found = capture.best_split(dev, (0,), {0: 39}, dev.look, 65536, 1e-4, 0.98, reports)
    assert all(sum(split.values()) <= 39 for split, _, _ in found.values())
