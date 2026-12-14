"""Arguments of the wrong kind are an `err.InvalidValue` or a `TypeError`, not an `AttributeError` or an `OverflowError` from inside"""
import numpy as np
import pytest

import pysdrlib
from pysdrlib import err


@pytest.fixture
def sdr():
    with pysdrlib.open("sim", realtime=False) as dev:
        dev.initialize(freq=100e6, rate=1e6)
        yield dev


@pytest.mark.parametrize("call, args, error", [
    ("put_on_gain", (np.zeros(4, np.complex64), [1, 2, 3], 10.0), TypeError),
    ("put_on_gain", (np.zeros(4, np.complex64), "meta", 10.0), TypeError),
    ("set_ports", ("auto",), TypeError),
    ("set_ports", (1e6,), TypeError),
    ("drop", (float("-inf"),), err.InvalidValue),
    ("drop", (10, float("nan")), err.InvalidValue),
    ("drop", ("a",), err.InvalidValue),
    ("sample_time", ({},), TypeError),
    ("sample_time", (7, 7), TypeError),
    ("describe_status", ("",), TypeError),
    ("describe_status", ([],), TypeError),
    ("start_rx", (float("-inf"),), err.InvalidValue),
    ("start_rx", (float("nan"),), err.InvalidValue),
    ("start_rx", ("a",), err.InvalidValue),
])
def test_a_wrong_argument_is_said_so(sdr, call, args, error):
    with pytest.raises(error):
        getattr(sdr, call)(*args)
    assert not sdr.state["rx"]


def test_the_right_ones_still_work(sdr):
    sdr.set_ports({})
    sdr.set_ports(None)
    sdr.drop(10)
    assert sdr.describe_status({}) == sdr.describe_status({})
