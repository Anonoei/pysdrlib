"""Finding servers with mDNS (pysdrlib.remote.discovery): needs no radio, only a network interface besides loopback"""
import socket
import sys
import time

import pytest

pytest.importorskip("zmq")
pytest.importorskip("zeroconf")

from pysdrlib import err
from pysdrlib.remote import Browser, Client, Server, discover, discovery, protocol
from pysdrlib.remote.cli import main as cli


LISTEN = 1.5    # seconds discover() listens
LOCK_PORT = 47653


@pytest.fixture(autouse=True)
def one_at_a_time():
    """Of these, one test runs at a time on a machine: several processes answering mDNS at once miss each other, as under
    `pytest -n`. The lock is a bound localhost port, which a process that dies lets go of"""
    deadline = time.monotonic() + 300
    with socket.socket() as lock:
        while True:
            try:
                lock.bind(("127.0.0.1", LOCK_PORT))
                break
            except OSError:
                assert time.monotonic() < deadline, f"port {LOCK_PORT} stayed taken"
                time.sleep(0.1)
        yield


def _lan_address():
    # a link-local address may be a disconnected adapter's (Windows), which can't be bound
    addresses = [a for a in discovery._interface_addresses() if not a.startswith("169.254.")]
    if not addresses:
        pytest.skip("no network interface besides loopback to advertise on")
    return addresses[0]


@pytest.fixture
def advertised():
    """A server on one of this machine's own addresses (not every interface), announced as `pytest-discovery`"""
    with Server(f"tcp://{_lan_address()}:0", devices=["sim"], lease=0, advertise=True, name="pytest-discovery") as s:
        yield s


def _mine(found, server):
    return [f for f in found if f["name"] == server.advertised_name]


class TestAdvertise:
    def test_found_with_its_endpoint(self, advertised):
        mine = _mine(discover(LISTEN), advertised)
        assert len(mine) == 1
        s = mine[0]
        assert s["address"] == advertised.endpoint
        assert s["kind"] == "server"
        assert s["proto"] == protocol.VERSION
        assert s["version"]

    def test_client_asks_what_it_has(self, advertised):
        address = _mine(discover(LISTEN), advertised)[0]["address"]
        with Client(address) as c:
            assert c.types() == ["sim"]
            assert c.list() == []

    def test_gone_after_stop(self):
        server = Server(f"tcp://{_lan_address()}:0", lease=0, advertise=True, name="pytest-discovery-stop").start()
        name = server.advertised_name
        server.stop()
        assert not [f for f in discover(LISTEN) if f["name"] == name]

    def test_cli_discover(self, advertised, capsys):
        cli(["discover", "--timeout", str(LISTEN), "--list"])
        out = capsys.readouterr().out
        assert advertised.endpoint in out
        assert advertised.advertised_name in out
        assert "no radios on this server" in out


def _until(done, seconds=10):
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline
        time.sleep(0.05)


class TestBrowser:
    def test_hears_a_server_come_and_go(self):
        heard = []
        with Browser(on_change=lambda servers: heard.append([s["name"] for s in servers])) as browser:
            server = Server(f"tcp://{_lan_address()}:0", lease=0, advertise=True, name="pytest-browser").start()
            try:
                name = server.advertised_name
                _until(lambda: _mine(browser.servers(), server))
                assert _mine(browser.servers(), server)[0]["address"] == server.endpoint
            finally:
                server.stop()
            _until(lambda: not [s for s in browser.servers() if s["name"] == name])
        assert any(name in names for names in heard) and name not in heard[-1]

    def test_a_browser_just_made_can_be_waited_on(self, advertised):
        with Browser() as browser:
            assert _mine(browser.servers(wait=10), advertised)
        with Browser(check=0) as quiet:   # (nobody need be there: it gives up when the time is up)
            started = time.monotonic()
            quiet.servers(wait=0.2)
            assert time.monotonic() - started < 5

    def test_a_callback_that_raises_or_closes_does_not_stick(self, advertised):
        calls = []
        def on_change(servers):
            calls.append(servers)
            browser.close()
            raise RuntimeError("the program's own")
        browser = Browser(on_change=on_change)
        _until(lambda: calls)
        _until(lambda: not browser._thread.is_alive())
        browser.close()


class TestVanished:
    def test_a_server_that_takes_no_connection_is_left_out_until_it_does(self):
        """Its announcement stands (nothing said it went), as when a server's machine loses power"""
        host = _lan_address()
        with socket.socket() as first:
            first.bind((host, 0))
            first.listen()
            port = first.getsockname()[1]
            advertiser = discovery.Advertiser(f"tcp://{host}:{port}", name="pytest-vanished").start()
        try:
            heard = []
            with Browser(on_change=lambda servers: heard.append(bool(_mine_by_name(servers, advertiser.name))),
                         check=0.2) as browser:
                _until(lambda: True in heard)
                _until(lambda: not _mine_by_name(browser.servers(), advertiser.name))
                assert heard[-1] is False
                with socket.socket() as again:
                    again.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    again.bind((host, port))
                    again.listen(64)
                    _until(lambda: _mine_by_name(browser.servers(), advertiser.name))
                    assert heard[-1] is True
        finally:
            advertiser.stop()


class TestOtherProtocol:
    @pytest.fixture
    def outdated(self, monkeypatch):
        """A server announcing the protocol before this one"""
        with monkeypatch.context() as m:
            m.setattr(protocol, "VERSION", protocol.VERSION - 1)
            advertiser = discovery.Advertiser(f"tcp://{_lan_address()}:5999", name="pytest-outdated").start()
        yield advertiser
        advertiser.stop()

    def test_left_out_and_said_why(self, outdated):
        for _ in range(4):   # (a slow machine can miss the announcement in one listen)
            errors = []
            assert not _mine_by_name(discover(LISTEN, errors=errors), outdated.name)
            why = [e for address, e in errors if address.endswith(":5999")]
            if why:
                break
        assert why and isinstance(why[0], err.ProtocolError) and "update the server" in str(why[0])
        assert _mine_by_name(discover(LISTEN, all_versions=True), outdated.name)

    def test_discover_and_open_report_it(self, outdated, monkeypatch):
        import pysdrlib
        real = discovery.discover
        def only_this_one(*args, errors=None, **kwargs):   # (not others on the network)
            mine = []
            real(*args, errors=mine, **kwargs)
            errors.extend(e for e in mine if e[0].endswith(":5999"))
            return []
        monkeypatch.setattr(discovery, "discover", only_this_one)
        for _ in range(4):   # (a slow machine can miss the announcement in one listen)
            errors = []
            assert pysdrlib.discover(local=False, zeroconf=True, timeout=LISTEN, errors=errors) == []
            if errors:
                break
        assert [type(e) for _, e in errors] == [err.ProtocolError]
        for _ in range(4):
            try:
                pysdrlib.open("*/sim", discover_timeout=LISTEN)
            except err.NoDevice as exc:
                if "update the server" in str(exc):
                    break
        else:
            pytest.fail("open() never reported the server's protocol")


def _mine_by_name(found, name):
    return [f for f in found if f["name"] == name]


class TestNotAdvertisable:
    def test_loopback(self):
        with pytest.raises(discovery.NotAdvertisable, match="only reachable from this machine"):
            Server("tcp://127.0.0.1:0", advertise=True)

    @pytest.mark.skipif(sys.platform == "win32", reason="ZeroMQ has no ipc:// transport on Windows")
    def test_ipc(self, tmp_path):
        with pytest.raises(discovery.NotAdvertisable, match="only a tcp server"):
            Server(f"ipc://{tmp_path}/c2", advertise=True)

    def test_cli_says_why(self):
        with pytest.raises(SystemExit, match="--advertise: .*only reachable"):
            cli(["server", "--bind", "tcp://127.0.0.1:0", "--advertise", "--scan-interval", "0"])

    def test_not_advertising_by_default(self):
        with Server("tcp://127.0.0.1:0") as s:
            assert s.advertised_name is None


class TestHelpers:
    def test_reachable_first(self, monkeypatch):
        import ipaddress
        monkeypatch.setattr(discovery, "_local_networks", lambda: [ipaddress.ip_network("10.0.1.0/24")])
        assert discovery._reachable_first(["192.168.122.1", "10.0.1.2", "100.64.0.1"]) == \
            ["10.0.1.2", "192.168.122.1", "100.64.0.1"]

    def test_a_link_local_address_is_not_announced_beside_a_real_one(self, monkeypatch):
        monkeypatch.setattr(discovery, "_interface_addresses", lambda: ["169.254.17.2", "10.0.1.2"])
        assert discovery._addresses("tcp://0.0.0.0:5555") == (["10.0.1.2"], 5555)
        monkeypatch.setattr(discovery, "_interface_addresses", lambda: ["169.254.17.2"])   # a direct cable: all there is
        assert discovery._addresses("tcp://0.0.0.0:5555") == (["169.254.17.2"], 5555)

    def test_without_zeroconf(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "zeroconf", None)
        with pytest.raises(err.NotSupported, match="zeroconf"):
            discover(0)


class TestConnectAnywhere:
    def test_connects_to_an_advertised_server(self, advertised, monkeypatch):
        import pysdrlib
        real = discovery.discover
        monkeypatch.setattr(discovery, "discover",       # only this test's server, not others on the network
                            lambda *a, **k: [s for s in real(*a, **k) if s["name"] == advertised.advertised_name])
        sdr = pysdrlib.open("*/sim", discover_timeout=LISTEN, init_kwargs={"realtime": False})
        try:
            assert sdr.address == advertised.endpoint and sdr.is_controller
        finally:
            sdr.close()

    def test_no_server_found(self, monkeypatch):
        import pysdrlib
        monkeypatch.setattr(discovery, "discover", lambda *a, **k: [])
        with pytest.raises(err.NoDevice, match="--advertise"):
            pysdrlib.open("*/sim")
