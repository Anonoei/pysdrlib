"""A client waits longer for a server to open a radio (a USRP's first open) than for any other call"""
import time

import pytest

pytest.importorskip("zmq")

from pysdrlib.remote import RemoteDevice, Server, settings


def slow(server, seconds):
    open_type = server._open_type
    def later(*a, **k):
        time.sleep(seconds)
        return open_type(*a, **k)
    server._open_type = later


def test_a_slow_open_is_waited_for(monkeypatch):
    monkeypatch.setattr(settings.client, "OPEN_TIMEOUT", 5.0)
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=30) as server:
        slow(server, 1.0)
        sdr = RemoteDevice(server.endpoint, "sim", timeout=0.3)
        sdr.open()
        try:
            assert sdr.id == "sim-0"
        finally:
            sdr.close()


def test_but_not_for_ever(monkeypatch):
    monkeypatch.setattr(settings.client, "OPEN_TIMEOUT", 0.3)
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=30) as server:
        slow(server, 1.5)
        with pytest.raises(TimeoutError, match="open"):
            RemoteDevice(server.endpoint, "sim", timeout=0.3).open()
