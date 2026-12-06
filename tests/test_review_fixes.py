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

def test_the_last_block_of_an_ended_recording_has_no_dc(tmp_path):
    path = tmp_path / "dc.cfile"
    np.full(2500, 0.5 + 0.25j, np.complex64).tofile(path)
    with pysdrlib.open("file", path=str(path), rate=1e6) as sdr:
        sdr.dc_correction = True
        with sdr.stream(1000, flush=False) as s:
            blocks = list(s)
    assert [len(b) for b in blocks] == [1000, 1000, 500]
    assert all(np.abs(b).max() < 1e-3 for b in blocks)

def test_add_record_command_records(tmp_path):
    ap = argparse.ArgumentParser()
    parser = options.add_record_command(ap.add_subparsers(required=True))
    out = tmp_path / "a.cfile"
    args = ap.parse_args(["record", "sim", "--rate", "1e6", "-o", str(out), "-n", "1000"])
    assert parser.prog.endswith("record")
    assert args.run(args) == 0
    assert out.stat().st_size == 8000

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
