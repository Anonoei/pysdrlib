"""What a stranger who reaches a server's sockets can and can't do (see `pysdrlib.remote`, "Security"): no more than the
requests say, and nothing that stops the server or cuts off other clients"""
import json
import struct
import sys
import threading
import time
from multiprocessing import shared_memory

import numpy as np
import pytest

zmq = pytest.importorskip("zmq")

import pysdrlib
from pysdrlib import err
from pysdrlib.remote import Client, Server, protocol
from pysdrlib.remote import server as server_mod
from pysdrlib.remote import control, discovery, settings
from pysdrlib.remote.control import Channel
from pysdrlib.remote.publisher import Publisher
from pysdrlib.shm import ShmReader, ring, stream


@pytest.fixture
def server():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0, max_devices=3) as s:
        yield s


def raw(endpoint, frames, kind=zmq.DEALER, wait=0.3):
    sock = zmq.Context.instance().socket(kind)
    sock.setsockopt(zmq.LINGER, 1000)
    sock.connect(endpoint)
    sock.send_multipart(frames)
    time.sleep(wait)
    return sock


def ask(endpoint, msg, timeout=3000):
    sock = zmq.Context.instance().socket(zmq.DEALER)
    sock.setsockopt(zmq.LINGER, 0)
    sock.connect(endpoint)
    try:
        sock.send(json.dumps({"id": 1, **msg}).encode())
        return json.loads(sock.recv()) if sock.poll(timeout) else None
    finally:
        sock.close()


def local(ep):
    return ep.replace("{host}", "127.0.0.1")


class TestFrames:
    def test_a_request_of_the_wrong_number_of_frames_is_answered_not_fatal(self, server):
        raw(server.endpoint, [b"a", b"b"]).close()
        assert ask(server.endpoint, {"op": "hello", "version": protocol.VERSION})["ok"]
        assert server._thread.is_alive()

    def test_a_device_control_socket_survives_one_too(self, server):
        with pysdrlib.device("remote", server.endpoint, "sim") as dev:
            ctrl = local(dev._endpoints["ctrl"])
            raw(ctrl, [b"a", b"b"]).close()
            assert ask(ctrl, {"op": "status"})["ok"]

    def test_the_transmit_socket_survives_a_bad_message(self, server):
        with pysdrlib.device("remote", server.endpoint, "sim") as dev:
            raw(local(dev._endpoints["tx"]), [b"x"], zmq.PUSH).close()
            raw(local(dev._endpoints["tx"]), [b"x", b"y", b"z", b"w"], zmq.PUSH).close()
            worker = server.workers[dev.id]
            assert all(t.is_alive() for t in worker._threads)

    def test_a_message_over_the_limit_is_refused(self, server):
        big = b'{"id":1,"op":"status","pad":"' + b"A" * settings.worker.MAX_REQUEST_BYTES + b'"}'
        with pysdrlib.device("remote", server.endpoint, "sim") as dev:
            ctrl = zmq.Context.instance().socket(zmq.DEALER)
            ctrl.setsockopt(zmq.LINGER, 0)
            ctrl.connect(local(dev._endpoints["ctrl"]))
            ctrl.send(big)
            assert not ctrl.poll(500)
            ctrl.close()
            assert ask(local(dev._endpoints["ctrl"]), {"op": "status"})["ok"]


class TestSubscriptions:
    def test_a_forged_unsubscribe_does_not_cut_off_a_subscriber(self, server):
        dev = pysdrlib.device("remote", server.endpoint, "sim", transport="zmq")
        dev.open()
        try:
            dev.start_rx()
            dev.read(4096, timeout=5)
            worker, topic = server.workers[dev.id], dev.id.encode()
            assert worker.publisher.subscribers(topic) == 1
            x = zmq.Context.instance().socket(zmq.XSUB)
            x.setsockopt(zmq.LINGER, 0)
            x.connect(local(dev._endpoints["rx"]))
            time.sleep(0.2)
            for junk in (b"\x00" + topic, b"\x02" + topic, b"\x01" + b"A" * 4096, b"\x00"):
                x.send(junk)
            time.sleep(0.5)
            dev.flush()
            assert len(dev.read(4096, timeout=5)) == 4096
            assert worker.publisher.subscribers(topic) == 1
            x.close()
        finally:
            dev.close()


class TestLimits:
    def test_a_server_hosts_no_more_than_it_allows(self, server):
        devs = [pysdrlib.device("remote", server.endpoint, "sim") for _ in range(3)]
        try:
            for d in devs:
                d.open()
            with pytest.raises(err.Busy, match="max_devices"):
                pysdrlib.device("remote", server.endpoint, "sim").open()
        finally:
            for d in devs:
                d.close()

    @pytest.mark.parametrize("kwargs", [{"channels": 10**9}, {"channels": 0}, {"block_samples": 10**9}])
    def test_a_simulated_radio_of_absurd_size_is_refused(self, server, kwargs):
        with pytest.raises(ValueError):
            pysdrlib.device("remote", server.endpoint, "sim", init_kwargs=kwargs).open()
        with Client(server.endpoint) as c:
            assert c.list() == []

    def test_a_driver_takes_from_a_client_no_host_file_or_device_string(self, server):
        s = Server("tcp://127.0.0.1:0", devices=["sim"])
        try:
            for dtype in ("tcpiq", "file", "shm", "uhd", "x310", "bladerf", "rtl_sdr", "hackrf"):
                try:
                    got = s.client_args(dtype)
                except ImportError:
                    continue   # (a driver that can't load here: no client can open it either)
                allowed = set(got["open"]) | set(got["init"])
                assert not allowed & {"host", "port", "path", "tx_path", "directory", "args", "listen"}, dtype
        finally:
            s.stop()   # (one left to the garbage collector can hang it)

    def test_methods_that_hold_the_device_or_look_at_the_machine_are_not_remote(self, server):
        with pysdrlib.device("remote", server.endpoint, "sim") as dev:
            for name in ("pump", "find", "sweep"):
                assert name not in dev.capabilities["methods"]

    @pytest.mark.parametrize("args, kwargs, name", [
        ((), {"count": 10**12}, "count"),
        ((0, 10**12), {}, "count"),
        ((), {"confirm": 10**12}, "confirm"),
        ((0, 1024, 1e-4, 0.98, 0.0, 10**12), {}, "confirm"),
        ((), {"skip": 10**12}, "skip"),
        ((), {"channel": [0, 0]}, "channel"),
    ])
    def test_find_gain_is_bounded_on_a_server(self, server, args, kwargs, name):
        with pysdrlib.device("remote", server.endpoint, "sim") as dev:
            with pytest.raises(err.InvalidValue, match=name):
                dev.find_gain(*args, **kwargs)

    def test_find_gain_within_the_limits_still_works(self, server):
        with pysdrlib.device("remote", server.endpoint, "sim") as dev:
            assert 0 <= dev.find_gain(0, 4096, timeout=float("inf")) <= 1
            assert 0 <= dev.find_gain(count=settings.worker.MAX_FIND_GAIN_SAMPLES // 2, confirm=0) <= 1

    def test_a_refused_argument_says_so_when_the_server_picks_the_radio(self, server, monkeypatch):
        unit = pysdrlib.devices.DeviceInfo("sim", "Sim A", "AAA", 0, {"serial": "AAA"})
        monkeypatch.setattr(server_mod.devices, "find", lambda *a, **k: [unit])
        reply = ask(server.endpoint, {"op": "open", "type": "sim", "need": {"channels": 1},
                                      "init_kwargs": {"bogus": 1}, "program": "test"})
        assert reply["error"]["type"] == "InvalidValue"
        assert not server.workers

    @pytest.mark.parametrize("op", ["open", "attach", "claim"])
    @pytest.mark.parametrize("program", [None, "", "  \n "])
    def test_a_controller_or_viewer_has_to_name_itself(self, server, op, program):
        worker, _ = server.open_device("sim")
        msg = {"op": op, "type": "sim", "device": worker.id, **({} if program is None else {"program": program})}
        reply = ask(server.endpoint, msg)
        assert reply["error"]["type"] == "ProtocolError" and "program" in reply["error"]["msg"]
        assert ask(server.endpoint, {**msg, "program": "pyspecan"}).get("error") is None

    def test_the_client_library_names_itself(self, server):
        from pysdrlib.remote import protocol
        with pysdrlib.open(f"{server.endpoint}/sim", claim=True) as sdr:
            assert sdr.program == protocol.default_program() != ""
            assert server.workers[sdr.id].program == sdr.program


class TestStrings:
    def test_a_clients_text_cannot_forge_a_log_line_or_send_escapes(self):
        assert server_mod._clean("x\n2026 ERROR forged\r\x1b[2J\x07end") == "x 2026 ERROR forged [2J end"
        assert server_mod._program("\x1b]0;title\x07tuner") == "]0;title tuner"
        assert server_mod._program("  \n ") is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shared memory")
class TestSharedMemory:
    @staticmethod
    def segment(capacity, size=32768 + 64):
        shm = shared_memory.SharedMemory(create=True, size=size)
        struct.pack_into("<QQQ", shm.buf, 0, 0x31204D5344525350, capacity, 1)
        return shm

    @pytest.mark.parametrize("capacity", [0, 2**61, 2**61 + 4, 2**64 - 1, 1000])
    def test_a_reader_refuses_a_header_the_segment_cannot_hold(self, capacity):
        shm = self.segment(capacity)
        try:
            with pytest.raises(ValueError):
                ring._samples.ShmRing(shm.buf)
        finally:
            shm.close()
            shm.unlink()

    def test_gap_records_that_are_nonsense_do_not_hang_a_reader(self):
        shm = self.segment(8, 32768 + 8 * 8)
        try:
            struct.pack_into("<Q", shm.buf, 64, 100)       # head
            struct.pack_into("<Q", shm.buf, 128, 100)      # reserve
            struct.pack_into("<Q", shm.buf, 192, 1)        # one gap ...
            struct.pack_into("<QQ", shm.buf, 320, 0, 0)    # ... of nothing
            r = ring._samples.ShmRing(shm.buf)
            out = np.empty(4, np.complex64)
            started = time.monotonic()
            r.read(out, 96)
            assert time.monotonic() - started < 2
            r.release()
        finally:
            shm.close()
            shm.unlink()

    def test_a_segment_name_is_one_a_server_makes(self):
        w = ring.ShmWriter(1 << 10, 3)
        try:
            assert ring.SEGMENT_NAME.fullmatch(w.name)
        finally:
            w.destroy()
        for bad in ("psdr-../x", "/etc/passwd", "other", "psdr-zz-1", "psdr-0123456789-1 "):
            assert not ring.SEGMENT_NAME.fullmatch(bad)

    def test_manifests_of_a_directory_others_can_write_are_not_believed(self, tmp_path):
        d = tmp_path / "shm"
        with stream.ShmStream("mine", 1e6, 1e8, directory=str(d), capacity=1 << 18):
            assert [m["name"] for m in stream.streams(str(d))] == ["mine"]
            d.chmod(0o777)
            assert stream.streams(str(d)) == []

    def test_a_directory_made_for_streams_is_private(self, tmp_path):
        d = tmp_path / "fresh"
        with stream.ShmStream("mine", 1e6, 1e8, directory=str(d), capacity=1 << 18):
            assert d.stat().st_mode & 0o077 == 0
        loose = tmp_path / "loose"
        loose.mkdir()
        loose.chmod(0o777)
        with stream.ShmStream("again", 1e6, 1e8, directory=str(loose), capacity=1 << 18):
            assert loose.stat().st_mode & 0o022 == 0     # ours: tightened


def test_the_log_says_who_each_client_is(server, caplog):
    import logging
    with caplog.at_level(logging.INFO, logger="pysdrlib"):
        with pysdrlib.open(f"{server.endpoint}/sim", claim=True, program="pyspecan") as sdr:
            sdr.start_rx()
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "client at 127.0.0.1: pysdrlib" in text
    assert "pyspecan at 127.0.0.1 in control" in text and "start_rx by pyspecan at 127.0.0.1" in text
    assert "closed by its controller, pyspecan at 127.0.0.1" in text


def test_a_radio_that_comes_back_has_the_id_it_had(server):
    for _ in range(3):
        with pysdrlib.open(f"{server.endpoint}/sim", claim=True) as sdr:
            assert sdr.id == "sim-0"
    first = server.open_device("sim")[0]
    second = server.open_device("sim")[0]
    server._close_worker(first)
    assert server.open_device("sim")[0].id == first.id and second.id == "sim-1"


def test_list_says_where_the_controller_is(server):
    from pysdrlib.remote import Client
    with pysdrlib.open(f"{server.endpoint}/sim", claim=True, program="pyspecan") as sdr:
        with Client(server.endpoint) as c:
            (listed,) = c.list()
            assert listed["program"] == "pyspecan" and listed["client"] == "127.0.0.1"
            assert c.metrics()["devices"][sdr.id]["client"] == "127.0.0.1"
    with Client(server.endpoint) as c:
        assert not c.list() or c.list()[0]["client"] is None


@pytest.mark.parametrize("argv, expected", [
    (["/usr/bin/rpps", "rx", "--device", "sim"], "rpps rx"),
    (["/usr/bin/pyspecan", "-d", "sim"], "pyspecan"),
    (["/home/me/scan.py", "hackrf"], "scan"),
    (["/src/rpps/__main__.py", "rx"], "rpps rx"),
])
def test_the_program_a_client_reports(monkeypatch, argv, expected):
    import sys
    from pysdrlib.remote import protocol
    monkeypatch.setattr(sys, "argv", argv)
    main = type(sys)("__main__")
    main.__spec__ = type("Spec", (), {"name": "rpps.__main__"})() if argv[0].endswith("__main__.py") else None
    monkeypatch.setitem(sys.modules, "__main__", main)
    assert protocol.default_program() == expected


class TestSizes:
    def test_the_c2_socket_refuses_a_frame_over_the_limit(self, server):
        sock = raw(server.endpoint, [b'{"id":1,"op":"list","pad":"' + b"A" * settings.worker.MAX_REQUEST_BYTES + b'"}'], wait=0)
        assert not sock.poll(500)
        sock.close(0)
        assert ask(server.endpoint, {"op": "hello", "version": protocol.VERSION})["ok"]

    def test_subscriptions_are_taken_in_a_batch_at_a_time(self):
        class Endless:
            """An XPUB with a subscription always waiting"""
            taken = 0
            def setsockopt(self, *a):
                pass
            def poll(self, timeout):
                return 1
            def recv(self):
                self.taken += 1
                return b"\x01sim-0"

        sock = Endless()
        pub = Publisher(sock, "sim-0", type("device", (), {"stream_number": 0})(), None, None, None, None, None, None)
        pub._poll_subscriptions()   # returns, for the pump to read the device
        assert sock.taken == settings.publisher.SUBSCRIPTIONS_PER_POLL


class TestTokens:
    @pytest.mark.parametrize("token", ["é", "\ud800", None, 7])
    def test_a_token_that_is_not_ascii_text_is_nobodys(self, server, token):
        worker, _ = server.open_device("sim", controlled=True)
        assert worker.is_controller(token) is False
        worker.expire()                     # (and while the controller may still come back)
        assert worker.is_controller(token) is False

    def test_one_does_not_end_the_transmit_thread(self, server):
        with pysdrlib.device("remote", server.endpoint, "sim") as dev:
            worker = server.workers[dev.id]
            raw(local(dev._endpoints["tx"]), ["é".encode(), b"h", b"p"], zmq.PUSH).close()
            raw(local(dev._endpoints["tx"]), [dev.token.encode(), b"bad header", b"p"], zmq.PUSH).close()
            assert all(t.is_alive() for t in worker._threads)
            assert worker.tx_refused == 1


class TestOperatorOnly:
    """tcpiq, udpiq and shm reach elsewhere than a radio: a client has them only once the operator names them"""
    @pytest.fixture
    def default(self):
        with Server("tcp://127.0.0.1:0", lease=0) as s:
            yield s

    def refused(self, server, dtype):
        reply = ask(server.endpoint, {"op": "open", "type": dtype, "program": "test"})
        return not reply["ok"] and reply["error"]["type"] == "NoDevice" and "cannot open" in reply["error"]["msg"]

    def test_not_offered_by_default(self, default):
        offered = ask(default.endpoint, {"op": "list"})["result"]["types"]
        assert "sim" in offered and not set(offered) & set(server_mod.OPERATOR_ONLY)
        for dtype in server_mod.OPERATOR_ONLY:
            assert self.refused(default, dtype)
        assert not default.workers

    def test_the_operator_opening_one_names_it(self, default):
        default.open_device("udpiq", kwargs={"host": "127.0.0.1", "port": 0})
        assert "udpiq" in default.types() and "tcpiq" not in default.types()

    def test_so_does_giving_clients_an_argument_of_one(self):
        with Server("tcp://127.0.0.1:0", client_args={"tcpiq": ["host"]}) as s:
            assert "tcpiq" in s.types() and "udpiq" not in s.types()

    def test_and_naming_it_in_devices(self):
        with Server("tcp://127.0.0.1:0", devices=["shm", "sim"]) as s:
            assert s.types() == ["shm", "sim"]


def test_a_tap_of_a_busy_radio_does_not_hold_up_the_server(server, monkeypatch):
    monkeypatch.setattr(settings.server, "TAP_WAIT", 0.2)
    with pysdrlib.device("remote", server.endpoint, "sim") as dev:
        with server.workers[dev.id].lock:   # as a long call into the radio holds it
            started = time.monotonic()
            with pytest.raises(err.Busy, match="busy"):
                dev.open_rx_tap(rate=100e3)
            assert time.monotonic() - started < 5
        assert list(server.workers) == [dev.id]


class TestAServersText:
    def test_control_characters_are_gone_from_a_reply(self):
        router = zmq.Context.instance().socket(zmq.ROUTER)
        router.setsockopt(zmq.LINGER, 0)
        port = router.bind_to_random_port("tcp://127.0.0.1")

        def serve():
            ident, _ = router.recv_multipart()
            router.send_multipart([ident, protocol.ok(1, {"name\x07": ["\x1b[2Jx\x9b31m\tline\nnext", 3]})])

        thread = threading.Thread(target=serve)
        thread.start()
        channel = Channel(f"tcp://127.0.0.1:{port}", 5)
        try:
            assert channel.request("list") == {"name": ["[2Jx31m\tline\nnext", 3]}
        finally:
            thread.join()
            channel.close()
            router.close()

    @pytest.mark.parametrize("bad", [{}, {"key": "k", "kind": "unit", "label": "x", "rank": ["a", 0, 0, 0]},
                                     {"key": "k", "kind": "unit", "label": "x", "rank": [0]}, "text"])
    def test_a_malformed_candidate_leaves_the_other_servers(self, monkeypatch, bad):
        good = {"key": "unit:sim", "kind": "unit", "label": "Sim", "rank": [False, 0, 0.0, 0.0]}

        class Fake:
            def __init__(self, address, timeout):
                self.address = address
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                pass
            def candidates(self, *args):
                return [bad] if "1111" in self.address else [good]

        monkeypatch.setattr(control, "Client", Fake)
        servers = [{"address": f"tcp://127.0.0.1:{p}", "name": str(p)} for p in (1111, 2222)]
        choices, _, reasons = discovery.rank(servers, need={"channels": 1})
        assert [c["candidate"] for c in choices] == [good]
        assert len(reasons) == 1 and "malformed" in reasons[0]


# --- transmitting is the operator's to allow --- #
def test_a_server_does_not_transmit_for_clients_unless_told_to(server):
    with pysdrlib.open(f"{server.endpoint}/sim", init_kwargs={"transmit": True}) as sdr:
        assert sdr.caps.channels["tx"] == 0 and not sdr.capabilities["can_transmit"]
        with pytest.raises(err.NotSupported, match="--allow-tx"):
            sdr.start_tx()
        with pytest.raises(err.NotSupported):   # and it can't be talked round
            sdr._call("disable_tx", False)
    assert server.caps_of("sim").channels["tx"] == 0
    with Client(server.endpoint) as c:
        with pytest.raises(err.NoDevice, match="cannot transmit"):
            c.candidates("sim", need={"tx": True})


def test_a_server_told_to_transmits():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0, allow_tx=True) as s:
        with pysdrlib.open(f"{s.endpoint}/sim", init_kwargs={"transmit": True}) as sdr:
            assert sdr.caps.channels["tx"] == 1 and sdr.capabilities["can_transmit"]
            sdr.start_tx()
            sdr.stop_tx()


def test_a_relay_does_not_transmit_unless_told_to():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0, shm=False, allow_tx=True) as far:
        radio, _ = far.open_device("sim", init_kwargs={"transmit": True})
        with Server("tcp://127.0.0.1:0", lease=0) as near:
            worker = near.relay(far.endpoint, radio.id)
            with pysdrlib.open(f"{near.endpoint}/{worker.id}") as sdr:
                sdr.claim()
                assert sdr.caps.channels["tx"] == 0 and not sdr.capabilities["can_transmit"]
                with pytest.raises(err.NotSupported, match="--allow-tx"):
                    sdr.start_tx()
        assert not radio.device.state["tx"]

