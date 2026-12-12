"""Client open arguments, read-only remote calls, the times of cut blocks, the watchdog's rate and a refused UHD rate"""
import inspect

import pytest

from pysdrlib import devices
from pysdrlib.base.stream import Event, RxMeta, _piece
from pysdrlib.base.watchdog import Watchdog

@pytest.mark.parametrize("name", devices.ls())
def test_client_open_args_are_ones_open_takes(name):
    try:
        cls = devices.get(name).Device
    except ImportError:
        pytest.skip("not built")
    takes = inspect.signature(cls._open).parameters
    if any(p.kind is p.VAR_KEYWORD for p in takes.values()):   # sim: the rest are its signal's
        takes = {*takes, *vars(cls).get("CLIENT_INIT_ARGS", ())}
    for arg in vars(cls).get("CLIENT_OPEN_ARGS", ()):
        assert ("serial_number" if arg == "serial" else arg) in takes, arg

def test_a_cut_piece_is_timed_at_each_rate_before_it():
    m = RxMeta(index=0, count=3000, freq=1e6, rate=1000.0, time=0.0, events=(Event(1000, "rate", 2000.0),))
    assert _piece(m, 2000, 3000).time == pytest.approx(1.0 + 0.5)
    gap = RxMeta(index=0, count=3000, freq=1e6, rate=1000.0, time=0.0, gaps=((1000, 200),),
                 events=(Event(1000, "rate", 2000.0),))
    assert _piece(gap, 2000, 3000).time == pytest.approx(1.0 + 0.6)

def test_remote_reads_are_readonly():
    pytest.importorskip("zmq")
    from pysdrlib.remote import protocol
    for method in ("sensors", "get_time", "rx_antenna_info", "get_rx_freq"):
        assert protocol.is_readonly(method)
    assert not protocol.is_readonly("set_time")

def test_the_same_rate_again_does_not_put_off_a_stall():
    now = [0.0]
    dog = Watchdog(stall_timeout=1.0, clock=lambda: now[0])
    dog.start(0)
    dog.set_rate(1000)
    for t in (0.6, 1.2):
        now[0] = t
        dog.set_rate(1000)
    assert dog.poll().stalled
    dog.set_rate(2000)   # another rate doesn't clear it: only samples do
    assert dog._stalled

def test_transmit_queue_is_sized_for_the_transmit_rate():
    from pysdrlib.base.native import NativeDevice
    sized = []

    class Stub:
        TX_BUFFER_SECONDS = 0.25
        tx_channels = (0,)
        _rx_rate = 1e6
        device = type("Native", (), {"set_tx_buffer": lambda self, n: sized.append(n), "start_tx": lambda self: None})()

        def get_tx_sample_rate(self, channel):
            return 4e6

    NativeDevice._start_tx(Stub())
    assert sized == [1_000_000]
