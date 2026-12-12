"""find_gain and need= through a server, a stream's last DC block, and options.add_record_command"""
import argparse

import numpy as np
import pytest

pytest.importorskip("zmq")

import pysdrlib
from pysdrlib import err, options
from pysdrlib.remote import Client, RemoteDevice, Server

@pytest.fixture
def remote():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as server:
        with RemoteDevice(server.endpoint, "sim") as sdr:
            sdr.open()
            sdr.claim()
            yield sdr

def test_a_server_refuses_to_capture_for_find_gain(remote):
    with pytest.raises(err.InvalidValue, match="capture"):
        remote._call("find_gain", capture=10**9)

def test_find_gain_of_several_channels_is_keyed_by_number(remote):
    assert list(remote.find_gain(channel=[0], count=4096)) == [0]
    assert list(remote.set_rx_gain("auto", channel=[0])) == [0]
    gains, x = remote.find_gain(channel=[0], count=4096, capture=1000)
    assert list(gains) == [0] and x.shape == (1, 1000)

def test_record_several_channels_with_auto_gain(remote, tmp_path):
    pysdrlib.record(remote, str(tmp_path / "r.cfile"), samples=1000, channel=[0], gain="auto")


@pytest.mark.parametrize("extra", [{"need": {"rate": 1e6}}, {"want": {"rate": 1e6}}])
def test_a_server_opens_a_named_sim_with_need(extra):
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as server:
        with Client(server.endpoint) as client:
            assert client.candidates("sim", **extra)
        with RemoteDevice(server.endpoint, "sim", **extra) as first:
            first.open()
            with RemoteDevice(server.endpoint, "sim", **extra) as second:   # another while that one is controlled
                second.open()
                assert second.id != first.id
