"""`Device.calibrate_tx`: the same call on every radio, `caps.tx_calibration` saying which have a calibration to run"""
import os

import pytest

from pysdrlib import err
from pysdrlib.base.caps import Capabilities, from_json, without_tx


def test_a_radio_without_a_transmitter_calibration_says_so(sdr, spec):
    if sdr.caps.tx_calibration:
        return
    if sdr.caps.channels.get("tx"):
        sdr.set_tx_freq(sdr.caps.default_freq)
    with pytest.raises(err.NotSupported):
        sdr.calibrate_tx()


def test_a_calibration_needs_a_tuned_idle_transmitter(sdr, spec):
    if not sdr.caps.tx_calibration:
        return
    with pytest.raises(err.InvalidValue, match="frequency"):
        sdr.calibrate_tx()
    sdr.set_tx_freq(915e6)
    sdr.start_tx()
    try:
        with pytest.raises(err.Busy):
            sdr.calibrate_tx()
    finally:
        sdr.stop_tx()


def test_a_usrp_calibrates_only_when_asked(make_sdr, spec):
    """UHD's own calibration puts a carrier pulse on the air: it is let through for the one stream `calibrate_tx` makes"""
    if spec.driver != "b210":
        return
    sdr = make_sdr()
    sdr.open()
    seen = []
    real_start = sdr.device.start_tx
    sdr.device.start_tx = lambda *a, **k: (seen.append(os.environ.get("PYSDRLIB_UHD_TX_CAL")), real_start(*a, **k))[1]
    try:
        sdr.initialize(freq=915e6, rate=1e6)
        sdr.start_tx(); sdr.stop_tx()
        assert seen == [None] and os.environ.get("PYSDRLIB_UHD_TX_CAL") is None   # (no calibration at a start)
        sdr.calibrate_tx()
        assert seen == [None, "auto"] and os.environ.get("PYSDRLIB_UHD_TX_CAL") is None
        assert sdr.device.of("set_tx_freq")   # (tuned first, where it calibrates)
    finally:
        sdr.close()


def test_the_caps_field_travels():
    c = Capabilities("loop", tx_calibration=True)
    assert from_json(c.json()).tx_calibration and not without_tx(c).tx_calibration


def test_quiet_is_the_default_and_start_tx_never_calibrates(sdr, spec):
    assert sdr.get_tx_quality() == "quiet"
    if not sdr.caps.tx_calibration:
        return
    ran = []
    sdr._calibrate_tx = lambda ch: ran.append(ch)
    sdr.set_tx_freq(915e6)
    sdr.start_tx(); sdr.stop_tx()
    assert ran == []


def test_clean_calibrates_at_a_start_far_from_the_last_calibration(sdr, spec):
    if not sdr.caps.tx_calibration:
        return
    ran = []
    sdr._calibrate_tx = lambda ch: ran.append(ch)
    assert sdr.set_tx_quality("clean") == "clean"
    sdr.set_tx_freq(915e6)
    sdr.start_tx(); sdr.stop_tx()
    sdr.start_tx(); sdr.stop_tx()                 # the same frequency: still calibrated
    sdr.set_tx_freq(915.05e6)
    sdr.start_tx(); sdr.stop_tx()                 # within 100 MHz
    assert ran == [0]
    sdr.set_tx_freq(433e6)
    sdr.start_tx(); sdr.stop_tx()
    assert ran == [0, 0] and sdr.status()["tx_calibrated"] == 433e6


def test_a_quality_is_quiet_or_clean(sdr):
    with pytest.raises(err.InvalidValue):
        sdr.set_tx_quality("loud")


def test_clean_changes_nothing_on_a_radio_without_a_calibration(sdr, spec):
    if sdr.caps.tx_calibration or not sdr.caps.channels.get("tx"):
        return
    sdr.set_tx_quality("clean")
    sdr.set_tx_freq(sdr.caps.default_freq)
    sdr.start_tx(); sdr.stop_tx()
    assert sdr.status()["tx_calibrated"] is None


def test_status_is_the_same_dict_on_every_radio(sdr, spec):
    s = sdr.status()
    assert {"open", "rx", "tx", "rx_freq", "tx_freq", "clock_source", "ref_locked", "lo_locked", "temperature", "time",
            "tx_calibrated", "tx_quality", "dc_correction", "settings"} <= set(s)
    assert s["open"] and not s["rx"] and not s["tx"]
