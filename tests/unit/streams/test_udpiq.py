"""udpiq: raw I/Q in UDP datagrams, over the loopback (no hardware). Python only: nothing to build beyond _samples"""
import socket
import time

import numpy as np
import pytest

import pysdrlib
from pysdrlib import err
from pysdrlib.base import convert
from pysdrlib.udpiq import UdpIq


@pytest.fixture
def sdr():
    s = pysdrlib.open("udpiq", host="127.0.0.1", port=0)
    s.initialize(freq=100e6, rate=1e6)
    yield s
    s.close()


@pytest.fixture
def sender():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    yield s
    s.close()


def tone(n):
    return np.exp(2j * np.pi * 0.01 * np.arange(n)).astype(np.complex64)


def send(sock, sdr, raw, size=1000):
    """`raw` bytes to `sdr`, in datagrams of `size` bytes (not a whole number of samples, unless it happens to be)"""
    for i in range(0, len(raw), size):
        sock.sendto(raw[i:i + size], ("127.0.0.1", sdr.port))
        if i // size % 16 == 15:
            time.sleep(0.001)   # don't overrun the loopback's buffer


def test_cf32_split_across_datagrams(sdr, sender):
    x = tone(20_000)
    sdr.start_rx()
    send(sender, sdr, x.tobytes(), size=1001)   # 1001: samples split across datagrams
    got, meta = sdr.read(len(x), timeout=5, meta=True)
    assert got.dtype == np.complex64
    np.testing.assert_array_equal(got, x)
    assert meta.index == 0 and not meta.gaps
    assert meta.hw_time is not None and abs(meta.hw_time - time.time()) < 5
    assert sdr.peer.startswith("127.0.0.1:") and sdr.datagrams > 0


@pytest.mark.parametrize("name", ["ci16", "cu8", "ci8", "cf32_be"])
def test_formats(name, sender):
    fmt = convert.sample_format(name)
    x = tone(8_000) * 0.5
    with pysdrlib.open(f"udpiq://127.0.0.1:0", sample_format=name) as sdr:
        sdr.initialize(rate=1e6)
        sdr.start_rx()
        send(sender, sdr, np.asarray(fmt.from_complex64(x)).tobytes(), size=999)
        got = sdr.read(len(x), timeout=5)
    np.testing.assert_allclose(got, fmt.to_complex64(fmt.from_complex64(x)), atol=1e-6)


def test_what_arrives_while_not_receiving_is_discarded(sdr, sender):
    raw = tone(1000).tobytes() + b"\x01\x02"   # and a partial sample: not kept either
    send(sender, sdr, raw)
    deadline = time.monotonic() + 2
    while sdr.datagrams < -(-len(raw) // 1000) and time.monotonic() < deadline:   # every one of them is in
        time.sleep(0.01)
    sdr.start_rx()
    x = tone(500) * 0.25
    send(sender, sdr, x.tobytes())
    np.testing.assert_array_equal(sdr.read(500, timeout=5), x)


def test_a_read_with_nothing_sent_times_out(sdr):
    sdr.start_rx()
    with pytest.raises(err.Timeout):
        sdr.read(100, timeout=0.2)


def test_a_port_in_use_raises_no_device():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)   # no SO_REUSEADDR
    s.bind(("127.0.0.1", 0))
    try:
        with pytest.raises(err.NoDevice):
            pysdrlib.open("udpiq", host="127.0.0.1", port=s.getsockname()[1])
    finally:
        s.close()


def test_not_listed_and_receive_only(sdr):
    assert UdpIq.find() == []
    assert sdr.caps.channels == {"rx": 1, "tx": 0}
    assert sdr.rx_gain_stages() == {}


def test_a_second_socket_cannot_take_a_ports_datagrams(sdr):
    with pytest.raises(err.NoDevice):
        pysdrlib.open("udpiq", host="127.0.0.1", port=sdr.port)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        with pytest.raises(OSError):
            s.bind(("127.0.0.1", sdr.port))
    finally:
        s.close()


@pytest.mark.parametrize("port", [-1, 65536, 70000])
def test_a_port_out_of_range_is_refused(port):
    with pytest.raises(pysdrlib.err.InvalidValue, match="port"):
        pysdrlib.open("udpiq", host="127.0.0.1", port=port)
