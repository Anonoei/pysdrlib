"""A server with no hardware that opens one type: `host/` with need or want opens that type"""
import pytest

pytest.importorskip("zmq")

import pysdrlib
from pysdrlib.remote import Server


def test_need_and_want_still_open_the_one_type_a_server_can_open():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as server:
        host = server.endpoint.removeprefix("tcp://")
        for ask in ({}, {"want": {"rate": 1e6}}, {"need": {"rate": 1e6}}):
            sdr = pysdrlib.open(f"{host}/", **ask)
            try:
                assert sdr.NAME == "sim" or type(sdr).__name__ == "RemoteDevice"
            finally:
                sdr.close()


def test_watch_takes_the_hosted_radio_that_is_receiving():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as server:
        host = server.endpoint.removeprefix("tcp://")
        idle = pysdrlib.open(f"{host}/sim")
        busy = pysdrlib.open(f"{host}/sim")
        try:
            busy.initialize(freq=100e6, rate=1e6)
            busy.start_rx()
            watcher = pysdrlib.open(f"{host}/", watch=True)
            try:
                assert watcher.id == busy.id and watcher.id != idle.id
            finally:
                watcher.close()
            with pytest.raises(pysdrlib.err.Busy):
                pysdrlib.open(f"{host}/", watch=True, claim=True)   # (both have a controller)
        finally:
            busy.close()
            idle.close()
        nothing = pysdrlib.open(f"{host}/", watch=True)   # (hosting none now: one is opened, as without `watch`)
        nothing.close()


def test_watch_with_a_need_or_want_still_attaches_to_the_hosted_radio():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as server:
        host = server.endpoint.removeprefix("tcp://")
        busy = pysdrlib.open(f"{host}/sim")
        try:
            watcher = pysdrlib.open(f"{host}/", watch=True, want={"rx": True})
            try:
                assert watcher.id == busy.id
            finally:
                watcher.close()
        finally:
            busy.close()
