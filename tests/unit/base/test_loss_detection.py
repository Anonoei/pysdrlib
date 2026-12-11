"""caps.loss_detection: what a program can see of the samples a receive stream loses, said by every driver"""
import dataclasses

import pytest

import pysdrlib

from pysdrlib.base import caps as _caps
from pysdrlib import testing

# What each driver declares, and why: a radio that stamps its packets places every loss, one that counts only some do, and one
# that gives neither shows only that fewer samples arrived than the rate needs
EXPECTED = {"b210": "complete", "bladerf": "partial", "hackrf": "rate_only", "rtl_sdr": "rate_only", "extio": "rate_only"}


def test_every_driver_declares_a_known_level(sdr, spec):
    assert sdr.caps.loss_detection in _caps.LOSS_DETECTION
    if spec.driver in EXPECTED:
        assert sdr.caps.loss_detection == EXPECTED[spec.driver]


def test_the_levels_run_weakest_first():
    assert _caps.LOSS_DETECTION == ("none", "rate_only", "partial", "complete")
    assert _caps.Capabilities(driver="").loss_detection == "none"


def test_it_crosses_the_wire(sdr):
    again = _caps.from_json(sdr.caps.json())
    assert again.loss_detection == sdr.caps.loss_detection
    assert again.timed_tx == sdr.caps.timed_tx and again.tx_rx_latency == sdr.caps.tx_rx_latency


def test_a_driver_with_another_word_is_a_problem(sdr):
    cls = type(sdr)
    bad = type("Bad", (cls,), {"CAPS": dataclasses.replace(cls.CAPS, loss_detection="mostly")})
    assert any("loss_detection" in p.message for p in testing.check_driver(bad))
    assert not any("loss_detection" in p.message for p in testing.check_driver(cls))


@pytest.mark.parametrize("name, level", [("sim", "complete"), ("file", "complete"), ("tcpiq", "rate_only"),
                                         ("udpiq", "rate_only"), ("shm", "partial")])
def test_the_python_drivers_declare_theirs(name, level):
    assert pysdrlib.devices.get(name).Device.CAPS.loss_detection == level
