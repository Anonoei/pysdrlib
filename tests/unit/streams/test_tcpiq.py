"""tcpiq: raw I/Q over TCP, as the client of a server that sends, or as the server a client sends to.

No hardware: everything talks over the loopback. The socket is read by the extension's own thread (no GIL), so these
need the built extension.
"""
import socket
import subprocess
import sys
import threading
import time

import numpy as np
import pytest

import pysdrlib
from pysdrlib import devices, err, testing
from pysdrlib.base import convert
from pysdrlib.tcpiq import settings

TcpIq = pytest.importorskip("pysdrlib.tcpiq").TcpIq
pytest.importorskip("pysdrlib.tcpiq.lib")


@pytest.fixture
def server():
    """A TCP server on the loopback that sends `payload` to the first client, then holds the connection `hold` seconds"""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    state = {"payload": b"", "hold": 0.5}

    def serve():
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        with conn:
            conn.sendall(state["payload"])
            time.sleep(state["hold"])

    threading.Thread(target=serve, daemon=True).start()
    state["port"] = srv.getsockname()[1]
    yield state
    srv.close()


@pytest.fixture
def listening():
    """A tcpiq device listening on a free loopback port, initialized at 1 MS/s"""
    sdr = pysdrlib.open("tcpiq", listen=True, host="127.0.0.1", port=0)
    sdr.initialize(freq=100e6, rate=1e6)
    yield sdr
    sdr.close()


def tone(n=100_000):
    return np.exp(2j * np.pi * 0.1 * np.arange(n)).astype(np.complex64)


def client(sdr):
    return socket.create_connection(("127.0.0.1", sdr.port), timeout=5)


def wait_for(cond, timeout=2.0):
    deadline = time.time() + timeout
    while not cond() and time.time() < deadline:
        time.sleep(0.01)
    return cond()


class TestClient:
    def test_is_a_shipped_driver_that_conforms(self):
        assert "tcpiq" in devices.ls()
        assert not testing.errors(testing.check_package("tcpiq"))
        assert pysdrlib.find("tcpiq") == []   # nothing to enumerate

    def test_reads_what_the_server_sends(self, server):
        x = tone()
        server["payload"] = x.tobytes()
        with pysdrlib.open("tcpiq", host="127.0.0.1", port=server["port"]) as sdr:
            sdr.initialize(freq=100e6, rate=1e6)
            sdr.start_rx()
            y = sdr.read(65536, timeout=2.0)
            sdr.stop_rx()
        assert y.dtype == np.complex64 and np.array_equal(y, x[:65536])

    @pytest.mark.parametrize("name", ["ci16", "ci8", "cu8", "cu16", "ci32", "cf64", "ci16_be", "ci4", "cf16", "cf16_be"])
    def test_other_sample_formats_and_split_samples(self, server, name):
        fmt = convert.sample_format(name)
        x = (0.5 * tone(40_000)).astype(np.complex64)
        raw = fmt.from_complex64(x).tobytes()
        cut = 250 * fmt.bytes_per_sample + 1
        server["payload"] = raw[:cut]   # ends mid-sample on purpose: whole samples only reach the ring
        sdr = pysdrlib.open("tcpiq", host="127.0.0.1", port=server["port"], sample_format=name)
        assert sdr.SAMPLE_FORMAT == fmt
        sdr.initialize(freq=1e6, rate=1e6)
        sdr.start_rx()
        y = sdr.read(250, timeout=2.0)
        sdr.stop_rx()
        sdr.close()
        assert len(y) == 250 and np.allclose(y, x[:250], atol=2 / fmt.full_scale + 1e-6)

    def test_end_of_stream_is_noticed(self, server):
        server["payload"] = tone(1000).tobytes()
        server["hold"] = 0.05
        sdr = TcpIq()
        sdr.open(host="127.0.0.1", port=server["port"])
        sdr.initialize(freq=1e6, rate=1e6)
        sdr.start_rx()
        assert wait_for(lambda: sdr.eof)
        assert len(sdr.read(1000, timeout=1.0)) == 1000   # what arrived is read first
        t = time.monotonic()
        with pytest.raises(err.Lost, match="server closed"):
            sdr.read(1000, timeout=5.0)
        assert time.monotonic() - t < 2.0   # at once, not after the timeout
        sdr.stop_rx()
        sdr.close()

    def test_needs_a_server_that_is_there(self):
        with pytest.raises(err.NoDevice, match="host"):
            pysdrlib.open("tcpiq")
        with socket.socket() as s:   # a port nothing listens on
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        with pytest.raises(err.NoDevice, match="cannot connect"):
            pysdrlib.open("tcpiq", host="127.0.0.1", port=port, timeout=1.0)


class TestServer:
    def test_receives_what_a_client_sends(self, listening):
        assert listening.port and listening.peer is None and listening.connections == 0
        listening.start_rx()
        x = tone()
        with client(listening) as c:
            c.sendall(x.tobytes())
            y = listening.read(len(x), timeout=2.0)
            assert listening.peer and listening.connections == 1
        assert np.array_equal(y, x)

    def test_samples_split_across_sends(self, listening):
        listening.start_rx()
        x = tone(10_000)
        raw = x.tobytes()
        with client(listening) as c:
            for i in range(0, len(raw), 1001):   # 1001 is no multiple of the 8 bytes of a sample
                c.sendall(raw[i:i + 1001])
                time.sleep(0.0005)
            y = listening.read(len(x), timeout=2.0)
        assert np.array_equal(y, x)

    def test_a_sender_connecting_dropping_and_a_rate_that_is_not_the_one_set_are_events(self, listening):
        heard = []
        listening.on_event(heard.append, kinds=set(listening.PEER_EVENTS.values()))
        listening.start_rx()
        with client(listening) as c:
            c.sendall(tone(200_000).tobytes())
            listening.read(1000, timeout=2.0)
            assert wait_for(lambda: any(e.kind == "peer_connected" for e in heard))
        assert wait_for(lambda: any(e.kind == "peer_dropped" for e in heard))
        assert all(e.detail for e in heard)

    def test_a_listener_added_after_the_sender_connected_hears_it_and_a_new_rate_is_said_again(self, listening):
        listening.start_rx()
        with client(listening) as c:
            c.sendall(tone(200_000).tobytes())
            listening.read(1000, timeout=2.0)
            assert wait_for(lambda: listening.peer)
            late = []
            listening.on_event(late.append, kinds={"peer_connected", "peer_rate"})
            assert [e.kind for e in late] == ["peer_connected"] and late[0].detail   # (said to it at once)

    def test_a_rate_that_is_not_the_one_set_is_said_again_when_the_rate_set_changes(self, listening, monkeypatch):
        import threading
        from types import SimpleNamespace
        fake = SimpleNamespace(listening=True, connections=1, replaced=0, peer="127.0.0.1:1", eof=False, rtl_header=False,
                               rtl_tuner_name="", rtl_tuner=0, rx_rate=1e6)
        heard = []
        listening.on_event(heard.append, kinds={"peer_rate"})
        stop = threading.Event()
        monkeypatch.setattr(settings.tcpiq, "WATCH", 0.01)
        t = threading.Thread(target=listening._watch, args=(fake, stop), daemon=True)
        t.start()
        try:
            listening.set_rx_sample_rate(2e6)
            assert wait_for(lambda: len(heard) == 1)           # (1 MS/s arrives, 2 MS/s is set)
            time.sleep(0.1)
            assert len(heard) == 1                             # (once)
            listening.set_rx_sample_rate(4e6)
            assert wait_for(lambda: len(heard) == 2)           # (and again for the new one)
        finally:
            stop.set()
            t.join(2)

    def test_accepts_the_next_client_after_one_leaves(self, listening):
        listening.start_rx()
        a, b = tone(5000), (0.5 * tone(5000)).astype(np.complex64)
        with client(listening) as c:
            c.sendall(a.tobytes())
            assert np.array_equal(listening.read(len(a), timeout=2.0), a)
        assert wait_for(lambda: listening.peer is None)
        with client(listening) as c:
            c.sendall(b.tobytes())
            assert np.array_equal(listening.read(len(b), timeout=2.0), b)
        assert listening.connections == 2

    def test_a_sender_is_never_held_up_and_drops_are_reported(self, listening):
        """The extension drains the socket however slowly Python reads: the ring drops the oldest, with the usual warning"""
        listening.start_rx()
        x = tone(4_000_000)   # 32 MB, 8x the 0.5 s queue at 1 MS/s
        with client(listening) as c:
            c.settimeout(5)
            c.sendall(x.tobytes())   # would time out if the server stopped reading
            assert wait_for(lambda: listening.device.rx_stats()["total"] == len(x), timeout=5)
        with pytest.warns(UserWarning, match="dropped because they were not read"):   # warn.Dropped
            y = listening.read(1000, timeout=1.0)
        assert np.array_equal(y, x[len(x) - 500_000:][:1000])   # the newest 0.5 s survive

    def test_what_arrives_while_not_receiving_is_discarded(self, listening):
        early, late = tone(30_001), (0.5 * tone(1000)).astype(np.complex64)
        with client(listening) as c:
            c.sendall(early.tobytes()[:-3])   # a split sample: what follows must still line up
            assert wait_for(lambda: listening.connections == 1)
            time.sleep(0.2)
            listening.start_rx()
            c.sendall(early.tobytes()[-3:] + late.tobytes())
            y = listening.read(1 + len(late), timeout=2.0)
        assert np.array_equal(y, np.concatenate([early[-1:], late]))   # the split one was completed while receiving

    def test_a_port_in_use_is_refused(self, listening):
        with pytest.raises(err.NoDevice, match="cannot listen"):
            pysdrlib.open("tcpiq", listen=True, host="127.0.0.1", port=listening.port)

    def test_close_while_a_client_is_connected(self):
        sdr = pysdrlib.open("tcpiq", listen=True, host="127.0.0.1", port=0)
        sdr.initialize(freq=1e6, rate=1e6)
        sdr.start_rx()
        with client(sdr) as c:
            c.sendall(tone(1000).tobytes())
            assert wait_for(lambda: sdr.connections == 1)
            sdr.close()   # joins the thread; must not hang
        assert not sdr.state["open"]


def rtl_header(tuner=5, gains=29):
    return b"RTL0" + tuner.to_bytes(4, "big") + gains.to_bytes(4, "big")


@pytest.fixture
def pieces():
    """A TCP server that sends its `chunks` to the first client one at a time, a pause between them (so the receiver
    sees them split), then holds the connection"""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    state = {"chunks": []}

    def serve():
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        with conn:
            for chunk in state["chunks"]:
                conn.sendall(chunk)
                time.sleep(0.03)
            time.sleep(0.5)

    threading.Thread(target=serve, daemon=True).start()
    state["port"] = srv.getsockname()[1]
    yield state
    srv.close()


class TestRtlTcpHeader:
    """rtl_tcp starts its stream with 12 bytes of dongle info: skipped, not read as samples"""

    def read_cu8(self, port, count):
        sdr = pysdrlib.open("tcpiq", host="127.0.0.1", port=port, sample_format="cu8")
        try:
            sdr.initialize(freq=100e6, rate=1e6)
            sdr.start_rx()
            y = sdr.read(count, timeout=2.0)
            sdr.stop_rx()
            return y, sdr.rtl_tcp
        finally:
            sdr.close()

    @pytest.mark.parametrize("split", [None, (1, 3, 5), (12,), (4, 9)], ids=["whole", "bytewise", "header-alone", "into-samples"])
    def test_skipped(self, pieces, split):
        x = (0.5 * tone(1000)).astype(np.complex64)
        data = rtl_header() + convert.UINT8.from_complex64(x).tobytes()
        cuts = [0, *np.cumsum(split or ()).tolist(), len(data)]
        pieces["chunks"] = [data[a:b] for a, b in zip(cuts, cuts[1:]) if b > a]
        y, info = self.read_cu8(pieces["port"], 1000)
        np.testing.assert_array_equal(y, convert.UINT8.to_complex64(data[12:]))
        assert info == {"tuner": "R820T", "tuner_type": 5, "gain_count": 29}

    def test_a_stream_without_it_is_untouched(self, pieces):
        data = b"RT" + bytes(range(256)) * 4   # starts like the magic, then isn't
        pieces["chunks"] = [data[:1], data[1:3], data[3:]]
        y, info = self.read_cu8(pieces["port"], len(data) // 2)
        np.testing.assert_array_equal(y, convert.UINT8.to_complex64(data))
        assert info is None

    def test_listening_each_client(self, listening):
        for tuner in (1, 6):
            with client(listening) as c:
                c.sendall(rtl_header(tuner, 14) + tone(5000).tobytes())
                if tuner == 1:
                    listening.start_rx()
                assert wait_for(lambda: listening.rtl_tcp is not None and listening.rtl_tcp["tuner_type"] == tuner)
            assert wait_for(lambda: listening.peer is None)
        listening.stop_rx()


class TestReconnect:
    """Listening: a client that drops is waited for, and the stream goes on when it (or another) connects"""

    def test_streams_again_after_the_client_reconnects(self, listening):
        x = tone(20_000)
        listening.start_rx()
        with client(listening) as c:
            c.sendall(x[:10_000].tobytes())
            first = listening.read(10_000, timeout=2.0)
        assert wait_for(lambda: listening.peer is None)   # dropped: waiting
        assert listening.state["rx"]
        with client(listening) as c:
            c.sendall(x[10_000:].tobytes())
            second = listening.read(10_000, timeout=2.0)
        np.testing.assert_array_equal(np.concatenate([first, second]), x)
        assert listening.connections == 2 and listening.reconnects == 0
        listening.stop_rx()

    def test_a_read_waits_through_the_gap(self, listening):
        listening.start_rx()
        got = {}
        reader = threading.Thread(target=lambda: got.update(x=listening.read(5000, timeout=5.0)))
        reader.start()
        time.sleep(0.3)   # nobody connected yet
        with client(listening) as c:
            c.sendall(tone(5000).tobytes())
            reader.join(5)
        assert len(got["x"]) == 5000
        listening.stop_rx()

    def test_a_reconnecting_client_takes_over_a_dead_connection(self, listening):
        listening.start_rx()
        stale = client(listening)   # connected, then silent: as a connection whose client vanished
        try:
            assert wait_for(lambda: listening.peer is not None)
            old = listening.peer
            with client(listening) as c:
                c.sendall(tone(5000).tobytes())
                y = listening.read(5000, timeout=2.0)
                assert listening.peer != old and listening.reconnects == 1
            np.testing.assert_array_equal(y, tone(5000))
        finally:
            stale.close()
        listening.stop_rx()


def paced_sender(port, rate, seconds, chunk=2000, hold=0.0):
    """A client that sends cf32 at `rate` samples/s, in real time, for `seconds`, then stays connected `hold` seconds"""
    def send():
        x = tone(chunk).tobytes()
        with socket.create_connection(("127.0.0.1", port), timeout=5) as c:
            t0 = time.monotonic()
            for i in range(int(rate * seconds / chunk)):
                delay = t0 + i * chunk / rate - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                c.sendall(x)
            time.sleep(hold)
    t = threading.Thread(target=send, daemon=True)
    t.start()
    return t


def read_for(sdr, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        sdr.read(1000, timeout=0.2)


class TestMeasuredRate:
    """How fast samples arrive is measured, and checks the declared Fs (it never sets it)"""

    def test_measured_and_agreeing(self, listening, recwarn):
        assert listening.measured_rate is None and listening.rate_mismatch is None   # nothing arrived yet
        listening.set_rx_sample_rate(200e3)
        listening.start_rx()
        sender = paced_sender(listening.port, 200e3, 2.0)
        read_for(listening, 1.8)
        assert listening.measured_rate == pytest.approx(200e3, rel=0.1)
        assert listening.rate_mismatch is False
        assert listening.get_rx_sample_rate() == 200e3
        assert not [w for w in recwarn if "rate is declared" in str(w.message)]
        sender.join()

    def test_a_mismatch_is_warned_once(self, listening, monkeypatch):
        monkeypatch.setattr(settings.tcpiq, "RATE_WINDOWS", 1)
        listening.start_rx()   # declared 1 MS/s; the sender streams 200 kS/s
        sender = paced_sender(listening.port, 200e3, 3.0)
        with pytest.warns(UserWarning, match="rate is declared as 1,000,000") as caught:   # warn.RateMismatch
            read_for(listening, 2.8)
        assert len([w for w in caught if "rate is declared" in str(w.message)]) == 1
        assert listening.rate_mismatch is True
        assert listening.get_rx_sample_rate() == 1e6   # untouched
        sender.join()

    def test_unknown_once_nothing_arrives(self, listening):
        listening.start_rx()
        sender = paced_sender(listening.port, 200e3, 1.5, hold=4.0)
        assert wait_for(lambda: listening.measured_rate, timeout=3.0)   # still connected, sending
        assert wait_for(lambda: listening.measured_rate is None, timeout=4.0)   # still connected, silent
        assert listening.peer is not None
        sender.join()

    def test_a_client_leaving_forgets_it(self, listening):
        listening.start_rx()
        paced_sender(listening.port, 200e3, 1.5).join()
        assert wait_for(lambda: listening.peer is None)
        assert listening.measured_rate is None

    def test_lost_when_nobody_reconnects_in_time(self):
        sdr = pysdrlib.open("tcpiq", listen=True, host="127.0.0.1", port=0, reconnect_timeout=0.3)
        try:
            sdr.initialize(freq=100e6, rate=1e6)
            sdr.start_rx()
            with client(sdr) as c:
                c.sendall(tone(5000).tobytes())
                sdr.read(5000, timeout=2.0)
            t = time.monotonic()
            with pytest.raises(err.Lost, match="has not reconnected"):
                sdr.read(5000, timeout=5.0)
            assert time.monotonic() - t < 2.0
            with client(sdr) as c:   # still listening: a client that comes later is read
                c.sendall(tone(5000).tobytes())
                np.testing.assert_array_equal(sdr.read(5000, timeout=2.0), tone(5000))
        finally:
            sdr.close()

    def test_no_timeout_before_the_first_client_or_when_none(self):
        for limit in (0.2, None):
            sdr = pysdrlib.open("tcpiq", listen=True, host="127.0.0.1", port=0, reconnect_timeout=limit)
            try:
                sdr.initialize(freq=100e6, rate=1e6)
                sdr.start_rx()
                if limit is None:   # a client came and went
                    with client(sdr) as c:
                        c.sendall(tone(100).tobytes())
                        sdr.read(100, timeout=2.0)
                    assert wait_for(lambda: sdr.peer is None)
                with pytest.raises(err.Timeout):   # waited, not Lost
                    sdr.read(100, timeout=0.6)
            finally:
                sdr.close()

    def test_default_is_ten_seconds(self, listening):
        assert listening.reconnect_timeout == 10.0


def test_what_happens_to_the_connection_is_logged(listening, caplog, monkeypatch):
    import logging
    monkeypatch.setattr(settings.tcpiq, "WATCH", 0.02)
    with caplog.at_level(logging.INFO, logger="pysdrlib"):
        with client(listening) as c:
            c.sendall(rtl_header() + tone(20_000).tobytes())
            assert wait_for(lambda: any("rtl_tcp server" in r.getMessage() for r in caplog.records))
        assert wait_for(lambda: any("dropped" in r.getMessage() for r in caplog.records))
    said = [r.getMessage() for r in caplog.records]
    assert any("connected" in m for m in said) and any("waiting for one to connect" in m for m in said)


NO_DESCRIPTORS = """
import os, resource, socket, time
from pysdrlib.tcpiq.lib import tcpiq
dev = tcpiq.listen("127.0.0.1", 0, "float", 32, 32)
dev.set_rx_buffer(100_000)
dev.start_rx()
first, second = socket.create_connection(("127.0.0.1", dev.port)), socket.socket()
while not dev.connections:
    time.sleep(0.01)
top = max(int(fd) for fd in os.listdir("/proc/self/fd"))
resource.setrlimit(resource.RLIMIT_NOFILE, (top + 1, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
held = []
try:
    while True:
        held.append(os.dup(0))
except OSError:
    pass
second.connect(("127.0.0.1", dev.port))   # waits in the backlog: there is no descriptor to accept it with
time.sleep(0.2)
first.sendall(bytes(8000))
assert dev.wait_rx(1000, 5.0) == 1000, dev.rx_stats()
dev.close()
"""


@pytest.mark.skipif(sys.platform != "linux", reason="uses /proc and RLIMIT_NOFILE")
def test_a_client_that_cannot_be_accepted_does_not_hold_up_the_one_connected():
    done = subprocess.run([sys.executable, "-c", NO_DESCRIPTORS], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("listen", [False, True])
@pytest.mark.parametrize("port", [-1, 70000])
def test_a_port_out_of_range_is_refused(port, listen):
    with pytest.raises(pysdrlib.err.InvalidValue, match="port"):
        pysdrlib.open("tcpiq", host="127.0.0.1", port=port, listen=listen)
