"""Target strings, PYSDRLIB_SERVERS and pysdrlib.discover"""
import sys
import time

import pytest

import pysdrlib
from pysdrlib import targets
from pysdrlib.targets import Target, parse_target


@pytest.fixture(autouse=True)
def _mdns_alone(mdns_alone):
    yield


@pytest.mark.parametrize("text, expect", [
    ("hackrf", Target(None, "hackrf")),
    ("hackrf@0000a06", Target(None, "hackrf", "0000a06")),
    ("radiohost/hackrf-0", Target("tcp://radiohost:5555", "hackrf-0")),
    ("radiohost:5556/hackrf@a06", Target("tcp://radiohost:5556", "hackrf", "a06")),
    ("tcp://10.0.0.5/uhd@31A2F7", Target("tcp://10.0.0.5:5555", "uhd", "31A2F7")),
    ("tcp://10.0.0.5:6000/uhd", Target("tcp://10.0.0.5:6000", "uhd")),
    ("ipc:///run/pysdrlib/c2/sim-0", Target("ipc:///run/pysdrlib/c2", "sim-0")),
    ("tcp://radiohost", Target("tcp://radiohost:5555", None)),
    ("radiohost/", Target("tcp://radiohost:5555", None)),
])
def test_parse(text, expect):
    assert parse_target(text) == expect


@pytest.mark.parametrize("text", ["hackrf", "hackrf@a06", "radiohost/hackrf-0", "radiohost:5556/hackrf@a06",
                                  "ipc:///run/c2/sim-0"])
def test_round_trip(text):
    t = parse_target(text)
    assert str(t) == text and parse_target(str(t)) == t


@pytest.mark.parametrize("text", ["", "  ", "@a06", "tcp:/hackrf", "://host:5555", "tcp://", "tcp://host:5555/a/b",
                                  "udp://host/sim", "host:99999/sim", "host:port/sim", "a b/sim", "ipc:///sim"])
def test_bad_targets(text):
    with pytest.raises(ValueError):
        parse_target(text)


@pytest.mark.parametrize("server", ["", "tcp://", "://host", "tcp://a/b", "tcp://host:0", "host:", "ipc://"])
def test_bad_servers(server):
    with pytest.raises(ValueError):
        targets.endpoint(server)


def test_ipv6_server():
    assert targets.endpoint("[::1]") == "tcp://[::1]:5555"
    assert parse_target("[fe80::1]:6000/sim-0") == Target("tcp://[fe80::1]:6000", "sim-0")


def test_tcpiq_lists_its_formats():
    from pysdrlib import tcpiq
    from pysdrlib.base import convert
    assert "cf32" in tcpiq.FORMATS and "cu8" in tcpiq.FORMATS and "ci16_be" in tcpiq.FORMATS
    for name in tcpiq.FORMATS:
        convert.sample_format(name)


def test_servers_from_the_environment(monkeypatch):
    monkeypatch.setenv("PYSDRLIB_SERVERS", "radiohost, 10.0.0.5:5556  tcp://x:7,ipc:///tmp/c2")
    assert targets.servers() == ["tcp://radiohost:5555", "tcp://10.0.0.5:5556", "tcp://x:7", "ipc:///tmp/c2"]
    monkeypatch.delenv("PYSDRLIB_SERVERS")
    assert targets.servers() == []


def test_local(monkeypatch):
    monkeypatch.delenv("PYSDRLIB_SERVERS", raising=False)
    sims = [r for r in pysdrlib.discover(virtual=True) if r.driver == "sim"]
    assert sims and sims[0].target == "sim" and sims[0].state == "attached" and sims[0].server is None
    with pysdrlib.open(sims[0]) as sdr:
        assert sdr.state["open"]


zmq = pytest.importorskip("zmq")
from pysdrlib.remote import Server  # noqa: E402


@pytest.fixture
def server():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as s:
        yield s


def test_discover_and_open_on_a_server(server, monkeypatch):
    monkeypatch.setenv("PYSDRLIB_SERVERS", server.endpoint)
    found = [r for r in pysdrlib.discover(local=False) if r.driver == "sim"]
    assert [r.state for r in found] == ["openable"]
    where = server.endpoint[len("tcp://"):]
    assert found[0].target == f"{where}/sim" and found[0].server == server.endpoint

    ctl = pysdrlib.open(found[0].target)   # opened there: its controller
    try:
        assert ctl.is_controller
        hosted = [r for r in pysdrlib.discover(local=False) if r.state == "hosted"]
        assert len(hosted) == 1 and hosted[0].controlled and hosted[0].id == ctl.id
        assert hosted[0].receiving is False and found[0].receiving is None
        ctl.initialize(freq=100e6, rate=1e6)
        ctl.start_rx()
        assert [r.receiving for r in pysdrlib.discover(local=False) if r.state == "hosted"] == [True]
        ctl.stop_rx()
        assert hosted[0].target == f"{where}/{ctl.id}" and "on " + where in hosted[0].label
        viewer = pysdrlib.open(hosted[0])   # attached, as a viewer
        try:
            assert viewer.id == ctl.id and not viewer.is_controller
        finally:
            viewer.close()
    finally:
        ctl.close()


def test_a_server_that_does_not_answer(server):
    errors = []
    t = time.monotonic()
    found = pysdrlib.discover(servers=[server.endpoint, "tcp://127.0.0.1:1"], local=False, timeout=0.5, errors=errors)
    assert time.monotonic() - t < 2.0   # asked at once
    assert any(r.driver == "sim" for r in found)
    assert [s for s, _ in errors] == ["tcp://127.0.0.1:1"]


def test_needs_hardware():
    from pysdrlib import devices
    assert [d for d in ("sim", "tcpiq", "udpiq", "shm", "hackrf", "bladerf", "b210") if not devices.needs_hardware(d)] == ["sim", "tcpiq", "udpiq", "shm"]


def test_remote_lists_only_openable_types_as_openable(monkeypatch):
    from pysdrlib import targets
    from pysdrlib import remote

    class FakeClient:
        def __init__(self, *a): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def listing(self):
            return {"types": ["sim", "hackrf", "b210"], "devices": [], "openable": ["sim"],
                    "available": [{"driver": "b210", "label": "B210", "serial": "1", "hosted": None}]}

    monkeypatch.setattr(remote, "Client", FakeClient)
    got = {(r.driver, r.state) for r in targets._remote("host:5556", 1)}
    assert got == {("sim", "openable"), ("b210", "attached")}


def test_a_server_named_by_two_of_its_addresses_is_one_server():
    assert targets.servers("127.0.0.1:5555, localhost:5555, lab:5556, localhost:5556") == \
        ["tcp://127.0.0.1:5555", "tcp://lab:5556", "tcp://localhost:5556"]
    assert targets.distinct_servers(["ipc:///tmp/a", "ipc:///tmp/a", "lab"]) == ["ipc:///tmp/a", "tcp://lab:5555"]
    assert targets.same_server("localhost:5556") == targets.same_server("tcp://127.0.0.1:5556") == "tcp://127.0.0.1:5556"


def test_discover_asks_a_server_once_however_it_is_named(server):
    port = server.endpoint.rsplit(":", 1)[1]
    found = pysdrlib.discover(servers=[server.endpoint, f"localhost:{port}"], local=False, timeout=1.0)
    assert [r.driver for r in found].count("sim") == 1


def test_a_unit_two_servers_reach_is_listed_once():
    from pysdrlib.targets import Radio, _unseen
    seen = set()
    first = [Radio("a", "x/hackrf-0", "hosted", "hackrf", serial="S1", server="x"), Radio("t", "x/sim", "openable", "sim", server="x")]
    second = [Radio("b", "y/hackrf-3", "hosted", "hackrf", serial="S1", server="y"), Radio("t", "y/sim", "openable", "sim", server="y"),
              Radio("c", "y/rtl", "attached", "rtl_sdr", serial=None, server="y")]
    both = _unseen(first, seen) + _unseen(second, seen)
    assert [r.label for r in both] == ["a", "t", "t", "c"]   # (a type a server can open is on each; no serial: no telling)


def test_a_request_for_any_server_takes_the_servers_to_ask():
    req = pysdrlib.options.request({}, "*/")
    assert req.server == "*"
    with pytest.raises(pysdrlib.err.NoDevice, match="no servers given"):
        req.open(servers=[])


@pytest.mark.parametrize("text", ["tcp://lab", "ipc:///run/pysdrlib"])
def test_a_server_with_its_scheme_is_a_server_address(text):
    assert targets.is_server_address(text)   # (and a target of its own: `open` picks a radio on it)


@pytest.mark.parametrize("text", ["192.168.1.10:5555", "radiohost:5556", "10.0.0.5", "[::1]:5555"])
def test_a_server_address_is_not_a_driver(text):
    assert targets.is_server_address(text)
    with pytest.raises(pysdrlib.err.NoDevice, match="is a server, not a driver.*/<driver>"):
        pysdrlib.open(text)
    with pytest.raises(pysdrlib.err.NoDevice, match="is a server, not a driver"):
        pysdrlib.options.request({}, text).open()


@pytest.mark.parametrize("text", ["hackrf", "hackrf@abc", "radiohost/hackrf", "sim", "tcpiq://host:1234", None, ""])
def test_a_driver_or_target_is_not_a_server_address(text):
    assert not targets.is_server_address(text)


def test_a_radio_that_cannot_be_tuned_says_so():
    assert pysdrlib.devices.get("shm").Device().caps.fixed and not pysdrlib.devices.get("sim").Device().caps.fixed
    assert [r.fixed for r in pysdrlib.discover(virtual=True) if r.driver == "sim"] == [False]


def test_eof_and_port_are_on_every_device():
    with pysdrlib.open("sim", realtime=False) as sdr:
        assert sdr.eof is False and sdr.port is None


def test_without_pyzmq_discover_still_lists_what_is_here(monkeypatch):
    monkeypatch.setitem(sys.modules, "zmq", None)   # (an import of it fails)
    errors = []
    found = pysdrlib.discover(servers=["radiohost", "lab:5556"], virtual=True, errors=errors)
    assert any(r.driver == "sim" for r in found)
    assert [s for s, _ in errors] == ["tcp://radiohost:5555", "tcp://lab:5556"] and all(isinstance(e, ImportError) and "pyzmq" in str(e) for _, e in errors)
    with pytest.raises(ImportError, match="pyzmq"):
        pysdrlib.discover(servers=["radiohost"], virtual=True)   # (nobody listening for errors: it is said)


def test_a_radio_has_a_label_and_the_top_level_has_what_programs_import():
    with pysdrlib.open("sim", realtime=False) as sdr:
        assert sdr.label.startswith(type(sdr).NAME)
        sdr.set_description("the roof one")
        assert sdr.label == "the roof one"
    assert pysdrlib.CLIP_LEVEL == 0.98 and callable(pysdrlib.format_antenna)


def test_a_radio_over_a_server_names_it_and_closing_takes_back_what_it_released(server):
    with pysdrlib.device("remote", server.endpoint, "sim") as sdr:   # (opened by this client: its own to close)
        sdr.open()
        assert sdr.label.endswith(f"({sdr.id}) on {targets.short(server.endpoint)}")
        sdr.release()
        assert not sdr.token
    assert all(r.state != "hosted" for r in pysdrlib.discover(servers=[server.endpoint], local=False))   # (closed there, not left hosted)
