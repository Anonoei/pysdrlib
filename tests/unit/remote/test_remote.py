"""Tests for the remote client/server (needs pyzmq). Everything runs against the sim device."""
import threading
import time
import numpy as np
import pytest
zmq = pytest.importorskip("zmq")
import pysdrlib
from pysdrlib import units
from pysdrlib import err
from pysdrlib.base import convert
from pysdrlib.remote import Client, RemoteDevice, Server, protocol
from support.remote_rigs import server, dev   # noqa: F401 (fixtures are used by name)


class TestProtocol:
    def test_block_roundtrip(self):
        x = (np.arange(10) + 1j * np.arange(10)).astype(np.complex64)
        header, payload = protocol.pack_block(7, 1.5, x)
        seq, ts, y, _, _ = protocol.unpack_block(header, memoryview(payload).cast("B"))
        assert seq == 7 and ts == 1.5 and y.dtype == np.complex64 and np.array_equal(x, y)

    @pytest.mark.parametrize("name", list(protocol.WIRE_FORMATS))
    def test_every_wire_format_roundtrips(self, name):
        fmt = protocol.wire_format(name)
        rng = np.random.default_rng(0)
        x = (rng.uniform(-0.9, 0.9, 1000) + 1j * rng.uniform(-0.9, 0.9, 1000)).astype(np.complex64)
        header, payload = protocol.pack_block(3, 0.0, x, fmt)
        seq, _, y, _, _ = protocol.unpack_block(header, memoryview(payload).cast("B"))
        assert seq == 3 and y.dtype == np.complex64 and y.shape == x.shape
        assert np.max(np.abs(x - y)) <= 1.5 / fmt.full_scale if fmt.kind != "float" else np.array_equal(x, y)
        assert memoryview(payload).nbytes == 1000 * fmt.bytes_per_sample

    def test_quantized_values_are_a_fixed_point(self):
        # what a device's native format can represent survives the wire exactly, in every layout
        for fmt in (convert.INT8, convert.UINT8, convert.INT12, convert.INT12_PACKED, convert.INT16):
            raw = fmt.from_complex64(np.linspace(-0.99, 0.99, 400).astype(np.float32).view(np.complex64)[:100])
            x = fmt.to_complex64(raw)
            header, payload = protocol.pack_block(0, 0.0, x, fmt)
            assert np.array_equal(protocol.unpack_block(header, memoryview(payload).cast("B"))[2], x), fmt

    def test_event_roundtrip(self):
        change = protocol.change(4, [(1000, "freq", 101e6, 0)], 1500, 1)
        header, payload = protocol.pack_event(2.0, change)
        assert protocol.is_event(header) and protocol.unpack_event(payload) == change
        assert not protocol.is_event(protocol.pack_block(0, 0.0, np.zeros(4, np.complex64))[0])

    def test_unknown_wire_format(self):
        with pytest.raises(ValueError, match="unknown wire format"):
            protocol.wire_format("int3")

    def test_bad_block(self):
        with pytest.raises(err.ProtocolError):
            protocol.unpack_block(b"short", b"")

    def test_error_roundtrip(self):
        with pytest.raises(err.NotOpen):
            protocol.raise_error({"type": "NotOpen", "msg": "x"})
        with pytest.raises(err.RemoteError, match="Weird: x"):
            protocol.raise_error({"type": "Weird", "msg": "x"})


class TestRemoteDevice:
    def test_registered_and_is_a_device(self, server):
        d = pysdrlib.device("remote", server.endpoint, "sim")
        assert isinstance(d, pysdrlib.Device) and "remote" not in pysdrlib.devices.ls()

    def test_needs_exactly_one_target(self, server):
        with pytest.raises(ValueError):
            RemoteDevice(server.endpoint)
        with pytest.raises(ValueError):
            RemoteDevice(server.endpoint, "sim", id="sim-0")

    def test_settings_and_state(self, dev):
        dev.initialize(freq=433e6, rate=2e6)
        assert dev.get_rx_freq() == 433e6 and dev.get_rx_sample_rate() == 2e6 and dev.get_rx_freq() == 433e6
        assert dev.set_rx_freq(1e9) == 1e9 and dev.get_rx_freq() == 1e9
        dev.set_rx_sample_rate(1e6)
        assert dev.get_rx_sample_rate() == 1e6
        assert dev.state["open"] and not dev.state["rx"]

    def test_device_specific_methods(self, dev):
        dev.initialize()
        assert dev.set_rx_if_gain(12) == 12          # not defined on RemoteDevice: resolved from capabilities
        assert "set_rx_if_gain" in dir(dev)
        assert dev.set_rx_gain(units.dB(30)) is not None and dev.get_rx_gain_db() == 30 and dev.get_rx_gains_db() == {"IF": 30, "BB": 0}   # generic layer still works alongside
        with pytest.raises(AttributeError):
            dev.set_nonexistent_gain(1)

    def test_remote_errors_keep_their_type(self, dev):
        with pytest.raises(err.NotOpen):
            RemoteDevice(dev.address, id=dev.id).start_rx()
        with pytest.raises(AttributeError):   # (the server's refusal, sent round the client's own check)
            dev._ctrl.exchange("call", method="_open", args=[], kwargs={}, token=dev.token)
        with pytest.raises(err.NotSupported, match="no remote method _open"):   # the client's: not a method the server has
            dev._call("_open")

    def test_capabilities(self, dev):
        caps = dev.capabilities
        assert caps["name"] == "Simulated" and not caps["can_transmit"]
        assert dev.caps.stage("rx", "IF").max == 40
        assert "get_samples" not in caps["methods"] and "open" not in caps["methods"]
        assert caps["methods"]["get_rx_freq"]["readonly"] and not caps["methods"]["set_rx_freq"]["readonly"]

    def test_rx_stream(self, dev):
        dev.initialize(freq=100e6, rate=1e6)
        dev.start_rx()
        assert dev.state["rx"]
        x = dev.read(300_000, timeout=10)
        assert x.dtype == np.complex64 and x.size == 300_000
        assert abs(np.fft.fftfreq(x.size, 1e-6)[np.argmax(np.abs(np.fft.fft(x)))]) > 0   # the tone made it across
        assert dev.dropped_blocks == 0
        dev.stop_rx()
        assert not dev.state["rx"]

    def test_get_samples_empty_when_idle(self, dev):
        assert dev.get_samples().size == 0

    def test_close_removes_device(self, server, dev):
        dev_id = dev.id
        dev.close()
        assert not dev.state["open"]
        with Client(server.endpoint) as c:
            assert dev_id not in [d["id"] for d in c.list()]
        with pytest.raises(err.NotOpen):
            dev.set_rx_freq(1e6)

    def test_context_manager(self, server):
        with pysdrlib.device("remote", server.endpoint, "sim") as d:
            assert d.state["open"]
        assert not d.state["open"]


class TestOwnership:
    def test_viewer_reads_but_cannot_control(self, server, dev):
        dev.initialize(freq=50e6, rate=1e6)
        dev.start_rx()
        with RemoteDevice(server.endpoint, id=dev.id) as v:
            assert not v.is_controller
            assert v.get_rx_freq() == 50e6 and v.state["rx"] and v.get_rx_freq() == 50e6
            assert v.read(100_000, timeout=10).size == 100_000
            for call in (lambda: v.set_rx_freq(1e6), v.stop_rx, lambda: v.set_rx_if_gain(1)):
                with pytest.raises(err.NotController):
                    call()
        assert dev.state["open"]        # a viewer closing doesn't close the device
        assert dev.get_rx_freq() == 50e6

    def test_a_viewer_that_attached_before_the_start_reads_once_it_starts(self, server, dev):
        dev.initialize(freq=50e6, rate=1e6)
        with RemoteDevice(server.endpoint, id=dev.id) as v:
            assert not v.state["rx"]
            with pytest.raises(err.NotStreaming, match="hasn't started it"):
                v.read(1000, timeout=1)
            dev.start_rx()                       # the viewer's state is now older than the server's
            assert not v.state["rx"]
            assert v.read(100_000, timeout=10).size == 100_000
            assert v.state["rx"]

    def test_multiple_viewers_each_get_samples(self, server, dev):
        dev.initialize(rate=1e6)
        dev.start_rx()
        with RemoteDevice(server.endpoint, id=dev.id) as a, RemoteDevice(server.endpoint, id=dev.id) as b:
            assert a.read(50_000, timeout=10).size == 50_000
            assert b.read(50_000, timeout=10).size == 50_000

    def test_one_controller(self, server, dev):
        with RemoteDevice(server.endpoint, id=dev.id) as v:
            with pytest.raises(err.Busy):
                v.claim()
            dev.release()
            v.claim()
            assert v.is_controller and v.set_rx_freq(2e6) == 2e6
            with pytest.raises(err.NotController):
                dev.set_rx_freq(3e6)
            v.release()

    def test_release_stops_streaming(self, server, dev):
        dev.initialize(rate=1e6)
        dev.start_rx()
        dev.release()
        assert not dev.is_controller
        deadline = time.monotonic() + 5.0   # (the server stops the streams on a thread of its own, after replying)
        while time.monotonic() < deadline and (dev.refresh(), dev.state["rx"])[1]:
            time.sleep(0.02)
        assert not dev.state["rx"]

    def test_viewer_cannot_close_device(self, server, dev):
        v = RemoteDevice(server.endpoint, id=dev.id)
        v.open()
        v.close()
        with Client(server.endpoint) as c:
            assert dev.id in [d["id"] for d in c.list()]

    def test_attach_unknown(self, server):
        with pytest.raises(err.NoDevice):
            RemoteDevice(server.endpoint, id="sim-99").open()


class TestVersions:
    def test_mismatch_names_the_side_to_update(self):
        assert protocol.mismatch(4, "0.5.0", 4, "0.4.9", "server") is None
        assert "update the client" in protocol.mismatch(4, "0.5.0", 3, "0.4.0", "client")
        assert "update the server" in protocol.mismatch(4, "0.4.0", 5, "0.5.0", "client")
        assert "update the server" in protocol.mismatch(5, "0.5.0", 4, "0.4.0", "server")
        assert "update the client" in protocol.mismatch(4, "0.4.0", 5, "0.5.0", "server")

    def test_hello_shares_versions(self, server):
        with Client(server.endpoint) as c:
            assert c.info["version"] == protocol.VERSION and c.info["pysdrlib"] == pysdrlib.__version__

    def test_a_send_with_no_peer_times_out(self):
        import zmq
        from pysdrlib.remote.control import Channel as _Channel
        c2 = _Channel("tcp://127.0.0.1:1", 0.3)   # (immediate: no queue before a peer, so a send blocks, as one does after a server restarts)
        try:
            c2.sock.close(0)
            c2.sock = zmq.Context.instance().socket(zmq.DEALER)
            c2.sock.setsockopt(zmq.LINGER, 0)
            c2.sock.setsockopt(zmq.IMMEDIATE, 1)
            c2.sock.connect(c2.endpoint)
            t = time.monotonic()
            with pytest.raises(TimeoutError, match="no connection"):
                c2.request("hello")
            assert time.monotonic() - t < 2
        finally:
            c2.close()

    def test_server_refuses_another_version(self, server):
        from pysdrlib.remote.control import Channel as _Channel
        c2 = _Channel(server.endpoint, 5.0)
        try:
            with pytest.raises(err.ProtocolError, match="update the client"):
                c2.request("hello", version=protocol.VERSION - 1, pysdrlib="0.0.1")
            with pytest.raises(err.ProtocolError, match="update the server"):
                c2.request("hello", version=protocol.VERSION + 1, pysdrlib="9.9.9")
            with pytest.raises(err.ProtocolError, match="update the client"):
                c2.request("hello")   # says no version
        finally:
            c2.close()

    def test_client_refuses_an_old_server(self, server, monkeypatch):
        monkeypatch.setattr(protocol, "VERSION", protocol.VERSION + 1)   # this client is newer than the server...
        monkeypatch.setattr(server, "_dispatch", lambda msg, real=server._dispatch: dict(   # ... which doesn't check
            real({**msg, "version": protocol.VERSION}), version=protocol.VERSION - 1)
            if msg.get("op") == "hello" else real(msg))
        with pytest.raises(err.ProtocolError, match="update the server"):
            Client(server.endpoint)


class TestServer:
    def test_a_bind_that_fails_leaves_no_zeromq_context(self, monkeypatch):
        """One left with an open socket can hang the process whenever the garbage collector reaches it"""
        made = []

        class Context(zmq.Context):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                made.append(self)

        with Server("tcp://127.0.0.1:0", devices=["sim"]) as taken:
            monkeypatch.setattr(zmq, "Context", Context)
            with pytest.raises(zmq.ZMQError):
                Server(taken.endpoint, devices=["sim"])
        assert len(made) == 1 and made[0].closed

    def test_unknown_or_disallowed_type(self, server):
        with pytest.raises(err.NoDevice):
            pysdrlib.device("remote", server.endpoint, "hackrf").open()
        with pytest.raises(err.NoDevice):
            pysdrlib.device("remote", server.endpoint, "nope").open()

    def test_failed_open_leaves_nothing_hosted(self, server):
        with pytest.raises(ValueError):
            pysdrlib.device("remote", server.endpoint, "sim", init_kwargs={"channels": 99}).open()
        with Client(server.endpoint) as c:
            assert c.list() == []

    def test_a_client_passes_a_driver_only_what_the_server_allows(self, server):
        for kwargs in ({"init_kwargs": {"bogus": 1}}, {"init_args": [1]}):
            with pytest.raises(err.InvalidValue, match="may not pass|keyword arguments only"):
                pysdrlib.device("remote", server.endpoint, "sim", **kwargs).open()
        with pytest.raises(err.InvalidValue, match="may not pass 'path'"):
            pysdrlib.device("remote", server.endpoint, "sim").open(path="/etc/passwd")
        with Client(server.endpoint) as c:
            assert c.list() == []

    def test_list(self, server, dev):
        with Client(server.endpoint) as c:
            assert c.types() == ["sim"]
            (d,) = c.list()
            assert d["id"] == dev.id and d["controlled"] and d["name"] == "Simulated"

    def test_ids_increment(self, server):
        with pysdrlib.device("remote", server.endpoint, "sim") as a, pysdrlib.device("remote", server.endpoint, "sim") as b:
            assert (a.id, b.id) == ("sim-0", "sim-1")

    def test_constructor_kwargs(self, server):
        with pysdrlib.device("remote", server.endpoint, "sim", init_kwargs={"block_samples": 4096}) as d:
            d.initialize(rate=1e6)
            d.start_rx()
            assert d.read(8192, timeout=10).size == 8192

    def test_port_range(self):
        with Server("tcp://127.0.0.1:0", port_range=(47000, 47100), devices=["sim"]) as s:
            worker, _ = s.open_device("sim")
            ports = [int(ep.rpartition(":")[2]) for ep in worker.endpoints.values()]
            assert all(47000 <= p <= 47100 for p in ports)

    @staticmethod
    def _refuse(monkeypatch, refused):
        """Binding a port in `refused` raises EACCES, as Windows does for one reserved (Hyper-V's ranges...)"""
        import errno
        import zmq
        real = zmq.Socket.bind
        def bind(sock, addr):
            port = addr.rpartition(":")[2]
            if port.isdigit() and int(port) in refused:
                raise zmq.ZMQError(errno.EACCES)
            return real(sock, addr)
        monkeypatch.setattr(zmq.Socket, "bind", bind)

    def test_a_port_windows_refuses_is_skipped(self, monkeypatch):
        from pysdrlib.remote import worker
        self._refuse(monkeypatch, {47000, 47001})
        monkeypatch.setattr(worker.sys, "platform", "win32")
        with Server("tcp://127.0.0.1:0", port_range=(47000, 47100), devices=["sim"]) as s:
            worker_, _ = s.open_device("sim")
            ports = [int(ep.rpartition(":")[2]) for ep in worker_.endpoints.values()]
            assert all(47002 <= p <= 47100 for p in ports)

    def test_a_device_that_cant_be_bound_leaves_the_server_closable(self, monkeypatch):
        """Its sockets are closed: one left open held the context, and the server's stop hung for ever"""
        import zmq
        self._refuse(monkeypatch, set(range(47000, 47101)))
        monkeypatch.setattr("pysdrlib.remote.worker.sys.platform", "linux")
        s = Server("tcp://127.0.0.1:0", port_range=(47000, 47100), devices=[])
        try:
            with pytest.raises(zmq.ZMQError):
                s.open_device("sim")
            assert s.workers == {}
        finally:
            closing = threading.Thread(target=s.stop, daemon=True)
            closing.start()
            closing.join(10)
            assert not closing.is_alive()

    def test_preopened_device_can_be_claimed(self):
        with Server("tcp://127.0.0.1:0", devices=["sim"]) as s:
            worker, token = s.open_device("sim")
            assert token is None
            with RemoteDevice(s.endpoint, id=worker.id) as d:
                d.claim()
                assert d.set_rx_freq(5e6) == 5e6

    def test_bad_bind(self):
        with pytest.raises(ValueError):
            Server("http://nope")

    def test_a_stalled_device_is_logged_once_and_the_stream_resumes(self):
        """The pump loop must neither die nor flood the log when the device raises StreamStalled"""
        import logging
        records = []
        class Collect(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())
        with Server("tcp://127.0.0.1:0", devices=["sim"]) as s:
            worker, _ = s.open_device("sim")
            worker.log.addHandler(Collect())
            sim, stalled, real = worker.device, [True], worker.device._rx_wait
            def rx_wait(*args, **kwargs):   # where a hardware device raises it
                if stalled[0]:
                    raise err.StreamStalled("sim stopped delivering")
                return real(*args, **kwargs)
            sim._rx_wait = rx_wait
            with RemoteDevice(s.endpoint, id=worker.id) as d:
                d.claim()
                d.initialize(freq=100e6, rate=1e6)
                d.start_rx()
                time.sleep(0.5)
                assert sum("stopped delivering" in m for m in records) == 1
                stalled[0] = False   # data resumes
                deadline = time.time() + 5
                samples = d.get_samples(timeout=0.2)
                while len(samples) == 0 and time.time() < deadline:
                    samples = d.get_samples(timeout=0.2)
                d.stop_rx()
                assert len(samples) > 0, "the stream did not resume after the stall"


def test_lease_expiry_takes_control_and_keeps_receiving():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0.5) as s:
        d = RemoteDevice(s.endpoint, "sim")
        d.open()
        d.initialize(rate=1e6)
        d.start_rx()
        d._beat_stop.set()          # stop the heartbeat: the controller "dies"
        d._beat.join()
        time.sleep(1.5)
        with Client(s.endpoint) as c:
            (info,) = c.list()
        assert not info["controlled"] and info["state"]["rx"] and info["state"]["open"]   # (receiving goes on)
        d.set_rx_freq(1e6)          # back within the grace: in control again, as if never gone
        with Client(s.endpoint) as c:
            (info,) = c.list()
        assert info["controlled"] and info["freq"] == 1e6
        d.close()


def test_lease_expiry_past_the_grace_is_final(monkeypatch):
    from pysdrlib.remote import settings as remote_settings
    monkeypatch.setattr(remote_settings.server, "RECLAIM_GRACE", 0.2)
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0.5) as s:
        d = RemoteDevice(s.endpoint, "sim")
        d.open()
        d.initialize(rate=1e6)
        d.start_rx()
        d._beat_stop.set()
        d._beat.join()
        time.sleep(1.5)
        with pytest.raises(err.NotController):
            d.set_rx_freq(1e6)


class TestSlowDevice:
    """A radio can take a long time to stop (the RX888's stop_rx once took a minute). The C2 thread answers every client,
    so it must keep answering meanwhile: `hello` and `list` (busy devices show their last status), lease expiry, release"""
    SLOW = 2.0

    @pytest.fixture
    def slow(self):
        def make(lease=0):
            server = Server("tcp://127.0.0.1:0", devices=["sim"], lease=lease).start()
            d = RemoteDevice(server.endpoint, "sim")
            d.open()
            d.initialize(rate=1e6)
            d.start_rx()
            device = server.workers[d.id].device
            real_stop, stops = device.stop_rx, []
            def stop_rx():
                time.sleep(self.SLOW)
                stops.append(time.monotonic())
                return real_stop()
            device.stop_rx = stop_rx
            made.append((server, d))
            return server, d, stops
        made = []
        yield make
        for server, d in made:
            server.stop()

    def answers_quickly(self, server, dev_id):
        start = time.monotonic()
        with Client(server.endpoint, 1.0) as c:
            (info,) = [w for w in c.list() if w["id"] == dev_id]
        assert time.monotonic() - start < 0.8, "the C2 thread waited on the device"
        return info

    def test_list_answers_while_a_controller_stops_the_stream(self, slow):
        import threading
        server, d, stops = slow()
        stopping = threading.Thread(target=d.stop_rx)
        stopping.start()
        time.sleep(0.3)   # the control thread is in stop_rx, holding the device
        info = self.answers_quickly(server, d.id)
        assert info["busy"] and info["controlled"] and info["rate"] == 1e6
        stopping.join()
        info = self.answers_quickly(server, d.id)
        assert not info.get("busy") and not info["state"]["rx"] and stops

    def test_lease_expiry_does_not_stall_the_server(self, slow, monkeypatch):
        from pysdrlib.remote import settings as remote_settings
        monkeypatch.setattr(remote_settings.server, "RECLAIM_GRACE", 0.0)   # (it isn't coming back)
        server, d, stops = slow(lease=0.4)
        worker = server.workers[d.id]
        monkeypatch.setattr(worker.publisher, "listened", lambda: False)   # (and nobody listens)
        worker.transient = False    # (hosted by the server: it stays open, and only its stream stops)
        d._beat_stop.set()          # the controller "dies" while streaming
        d._beat.join()
        time.sleep(0.8)             # the lease runs out: the stream is stopped, slowly, off the C2 thread
        info = self.answers_quickly(server, d.id)
        assert not info["controlled"]
        time.sleep(self.SLOW + 0.3)
        assert stops and not self.answers_quickly(server, d.id)["state"]["rx"]

    def test_release_does_not_stall_the_server_or_stop_a_new_controllers_stream(self, slow):
        server, d, stops = slow()
        worker = server.workers[d.id]
        with worker.lock:                    # the device is busy (another call into it)
            start = time.monotonic()
            d.release()
            assert time.monotonic() - start < 0.8
            token = worker.claim("next")     # and someone takes it over before the old stream is stopped
        time.sleep(0.3)
        assert worker.token == token
        # the background stop found a controller: that one decides about the stream
        assert worker.device.state["rx"] and not stops
        worker.release()
        assert stops and not worker.device.state["rx"]


def test_heartbeat_keeps_control():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0.6) as s:
        with RemoteDevice(s.endpoint, "sim") as d:
            time.sleep(1.8)
            assert d.set_rx_freq(1e6) == 1e6
