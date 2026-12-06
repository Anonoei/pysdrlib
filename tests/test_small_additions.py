import numpy as np
import pytest

import pysdrlib
from pysdrlib import Formats, units


def test_set_rx_chain_changes_one_field():
    with pysdrlib.open("sim", channels=2) as sdr:
        sdr.set_chains([pysdrlib.Chain(lo=9.75e9, name="lnb")])
        sdr.set_rx_chain(1, polarization="H")
        assert sdr._chain("rx", 1).polarization == "H" and sdr._chain("rx", 1).lo == 9.75e9
        assert sdr._chain("rx", 0).polarization is None and len(sdr.get_chains()) == 2
        sdr.set_rx_chain(1, polarization="V")
        assert len(sdr.get_chains()) == 2 and sdr._chain("rx", 1).polarization == "V"
        with pytest.raises(TypeError):
            sdr.set_rx_chain(0, direction="tx")


def test_a_channel_without_a_chain_gets_one():
    with pysdrlib.open("sim") as sdr:
        assert sdr.set_rx_chain(0, lo=1e6).lo == 1e6 and len(sdr.get_chains()) == 1


def test_require():
    pysdrlib.require("0.1")
    pysdrlib.require(pysdrlib.__version__)
    with pytest.raises(ImportError, match="99.0"):
        pysdrlib.require("99.0")
    with pytest.raises(ValueError):
        pysdrlib.require(">=1")


@pytest.mark.parametrize("text,expected", [("118M-174M", (118e6, 174e6)), (" 1e-3 - 2k ", (1e-3, 2000.0)), ("5-5", (5.0, 5.0))])
def test_parse_range(text, expected):
    assert units.parse_range(text) == expected


@pytest.mark.parametrize("text", ["118M", "174M-118M", "a-b", "1-2-3", 5])
def test_parse_range_refuses(text):
    with pytest.raises(units.UnitError):
        units.parse_range(text)


def test_dtypes_and_converters():
    assert Formats.ci16t.dtype == np.dtype("<i2") and Formats.cf32_be.dtype == np.dtype(">f4") and Formats.ci4t.dtype is None
    assert pysdrlib.sample_format("ci8") == pysdrlib.SampleFormat("int", 8, 8)
