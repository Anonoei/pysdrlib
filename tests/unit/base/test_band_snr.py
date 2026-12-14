import numpy as np
import pytest

import pysdrlib
from pysdrlib import err
from pysdrlib.base import bandsnr


def test_a_band_is_the_mean_of_powers():
    p = np.full(8, -60.0)
    p[2] = -40.0
    mask = np.zeros(8, bool)
    mask[:4] = True
    assert bandsnr.band_db(p, mask) == pytest.approx(10 * np.log10((3 * 1e-6 + 1e-4) / 4), abs=1e-6)


def test_a_line_that_comes_only_with_some_gains_is_a_spur_and_one_always_there_is_not():
    base = np.full(64, -90.0)
    low, high = base.copy(), base.copy()
    low[10] = high[10] = -50.0       # always there: a signal
    high[20] = -50.0                  # only at the higher gain: distortion
    mask = np.ones(64, bool)
    out = bandsnr.spur_bins({10.0: low, 20.0: high}, mask, 10.0)
    assert out[10.0] == [] and len(out[20.0]) == 1 and out[20.0][0] == pytest.approx(40.0)


def test_signal_and_empty_come_together_and_in_order():
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(freq=100e6, rate=2e6)
        with pytest.raises(err.InvalidValue):
            sdr.find_gain(signal=(100.1e6, 100.2e6))
        with pytest.raises(err.InvalidValue):
            sdr.find_gain(signal=(100.2e6, 100.1e6), empty=(100.5e6, 100.6e6))
        with pytest.raises(err.InvalidValue):
            sdr.find_gain(signal=(100.1e6, 100.2e6), empty=(100.15e6, 100.3e6))


def test_find_gain_picks_a_gain_for_named_bands():
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(freq=100e6, rate=2e6)
        found = sdr.find_gain(signal=(99.6e6, 99.9e6), empty=(100.3e6, 100.6e6), report=True)
        assert 0.0 <= found.gain <= 1.0
        assert found.floor_db
        assert set(found.band_snr_db) == set(found.spur_db) == set(found.floor_db) and found.band_snr_db
        again = type(found).from_dict(found.to_dict())
        assert again.band_snr_db == found.band_snr_db and again.spur_db == found.spur_db


def test_dc_and_its_leakage_are_in_neither_band():
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(freq=100e6, rate=2e6)
        with pytest.raises(err.InvalidValue, match="away from DC"):
            sdr.find_gain(signal=(99.9999e6, 100.0001e6), empty=(100.3e6, 100.6e6))


def test_bands_work_over_a_server():
    from pysdrlib.remote import Server
    server = Server("tcp://127.0.0.1:0", devices=["sim"], lease=0).start()
    try:
        with pysdrlib.open(f"{server.endpoint.removeprefix('tcp://')}/sim") as sdr:
            sdr.initialize(freq=100e6, rate=2e6)
            rep = sdr.find_gain(signal=(99.6e6, 99.9e6), empty=(100.3e6, 100.6e6), report=True)
            assert 0.0 <= rep.gain <= 1.0 and rep.band_snr_db and rep.spur_db.keys() == rep.band_snr_db.keys()
    finally:
        server.stop()
