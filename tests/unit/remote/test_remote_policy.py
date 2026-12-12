"""What a server lets a client call and pass, what crosses the wire as it is (errors, how the device is after a change),
and that its C2 thread waits for no one radio"""
import inspect
import threading
import time

import pytest

zmq = pytest.importorskip("zmq")

import pysdrlib
from pysdrlib import devices, err
from pysdrlib.base.device import Device
from pysdrlib.base.native import NativeDevice
from pysdrlib.remote import Client, RemoteDevice, Server, protocol
from pysdrlib.remote import inventory, server as server_mod
from pysdrlib.remote import worker as worker_mod
from pysdrlib.remote import settings
from pysdrlib.sim import Sim


@pytest.fixture
def server():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as s:
        yield s


@pytest.fixture
def dev(server):
    with RemoteDevice(server.endpoint, "sim", init_kwargs={"channels": 2}) as d:
        yield d


# --- errors --- #
ERRORS = [v for v in vars(err).values() if isinstance(v, type) and issubclass(v, err.Error)]


@pytest.mark.parametrize("cls", ERRORS + [ValueError, TypeError, KeyError, AttributeError, NotImplementedError,
                                          RuntimeError, TimeoutError], ids=lambda c: c.__name__)
def test_every_error_crosses_the_wire_as_itself(cls):
    reply = protocol.unpack(protocol.fail(1, cls("why")))
    with pytest.raises(cls, match="why") as got:
        protocol.raise_error(reply["error"])
    assert type(got.value) is cls


def test_what_an_error_carries_crosses_too():
    dropped = err.Dropped("lost some")
    dropped.lost = 12
    for exc, name, value in ((err.NoDevice("none", reason="unmet"), "reason", "unmet"), (dropped, "lost", 12)):
        with pytest.raises(type(exc)) as got:
            protocol.raise_error(protocol.unpack(protocol.fail(1, exc))["error"])
        assert getattr(got.value, name) == value


# --- what a client may call --- #
def public_methods(*classes):
    return {n for cls in classes for part in cls.__mro__[:-1] for n, v in vars(part).items()   # (and its mixins)
            if not n.startswith("_") and (inspect.isfunction(v) or isinstance(v, classmethod))}


def test_every_public_device_method_is_remote_or_deliberately_local():
    methods = public_methods(Device, NativeDevice)
    assert not protocol.REMOTE_METHODS & protocol.LOCAL_METHODS
    assert not methods - protocol.REMOTE_METHODS - protocol.LOCAL_METHODS, "add to protocol.REMOTE_METHODS or LOCAL_METHODS"
    assert not (protocol.REMOTE_METHODS | protocol.LOCAL_METHODS) - methods, "no longer a Device method"


def test_a_server_offers_what_the_driver_declares_and_no_more(server):
    class More(Sim):
        REMOTE_METHODS = ("declared", "open", "_private")   # (a driver can't offer what is never remote)

        def declared(self):
            return 1

        def undeclared(self):
            return 2

    device = More()
    device.open()
    try:
        names = worker_mod.remote_methods(device)
    finally:
        device.close()
    assert "declared" in names and "set_rx_if_gain" in names and "set_rx_freq" in names
    assert not {"undeclared", "open", "_private", "pump", "set_chains"} & set(names)


def test_stage_setters_and_driver_methods_work_remotely(dev):
    assert dev.set_rx_if_gain(8) == 8
    dev.set_tone(1000.0)
    assert "pump" not in dev.capabilities["methods"]


# --- what a client may pass --- #
SHIPPED = ("rtl_sdr", "hackrf", "uhd", "b210", "x310", "x410", "bladerf", "extio", "tcpiq", "sim", "shm", "file")


@pytest.mark.parametrize("dtype", SHIPPED)
def test_what_clients_may_pass_each_shipped_driver(server, dtype):
    try:
        got = server.client_args(dtype)
    except ImportError as e:
        pytest.skip(str(e))
    serial = ("serial", "serial_number")
    if dtype == "sim":
        assert set(got["open"]) == {*serial, "index", "strict", "ddc"} | set(got["init"]) and "air" in got["init"] and len(got["init"]) == 26
    else:
        takes = {"rtl_sdr": serial + ("index",), "hackrf": serial, "bladerf": serial, "shm": serial,
                 **{usrp: serial + ("addr",) for usrp in ("uhd", "b210", "x310", "x410")}}
        ddc = ("ddc",) if all(devices.get(d).Device.DDC for d in (devices.members(dtype) if dtype in devices.families() else [dtype])) else ()   # (the software DDC, a bool, where it has one)
        assert got == {"init": (), "open": takes.get(dtype, ()) + ("strict",) + ddc}   # (only what its `_open` takes)


def test_another_driver_takes_nothing_unless_the_operator_says(monkeypatch):
    class Theirs(Sim):   # inheriting from one that allows plenty
        pass

    monkeypatch.setattr(devices, "get", lambda name: type("module", (), {"Device": Theirs}))
    s = Server("tcp://127.0.0.1:0", devices=["theirs"], client_args={})
    allowed = Server("tcp://127.0.0.1:0", devices=["theirs"], client_args={"theirs": ["host"]})
    try:
        assert s.client_args("theirs") == {"init": (), "open": ()}
        with pytest.raises(err.InvalidValue, match="may not pass"):
            s.open_device("theirs", kwargs={"serial": "1"}, client=True)
        assert allowed.client_args("theirs") == {"init": ("host",), "open": ("host",)}
    finally:
        s.stop()
        allowed.stop()


# --- how the device is, after a change --- #
def test_the_cached_tuning_is_receive_channel_0s(server, dev, monkeypatch):
    dev.initialize(freq=100e6, rate=2e6)
    device = server.workers[dev.id].device
    for kwargs in ({"channel": 1}, {}):   # whatever one channel's setting changes, channel 0 is what is kept
        dev.set_rx_freq(150e6 if kwargs else 120e6, **kwargs)
        assert dev.heard_tuning == (device.get_rx_freq(0), 2e6)
    monkeypatch.setattr(device, "get_rx_freq", lambda channel=0: 111.0 if channel == 0 else 222.0)   # (apart)
    dev.set_rx_freq(200e6, channel=1)
    assert dev.heard_tuning[0] == 111.0
    dev.start_rx()
    assert dev.state["rx"] and dev.rx_channels == (0,)
    dev.stop_rx()
    assert not dev.state["rx"]


# --- ownership --- #
def test_control_lost_while_a_call_waits_for_the_device_refuses_it(server, dev):
    worker = server.workers[dev.id]
    before = worker.device.get_rx_freq()
    raised = []

    def call():
        try:
            dev.set_rx_freq(before + 1e6)
        except Exception as e:
            raised.append(e)

    with worker.lock:
        t = threading.Thread(target=call)
        t.start()
        time.sleep(0.3)     # it is past the first check, waiting for the device
        worker.token = "another's"
    t.join(5)
    assert raised and isinstance(raised[0], err.NotController)
    assert worker.device.get_rx_freq() == before


def test_a_claim_records_what_the_program_needs(server, dev):
    worker = server.workers[dev.id]
    worker.release()
    worker.claim("p", {"rate": 1e6}, {})
    assert (worker.program, worker.need, worker.want) == ("p", {"rate": 1e6}, None)


# --- the C2 thread waits for no one radio --- #
def test_caps_of_a_busy_device_does_not_wait_for_it(server, dev):
    worker = server.workers[dev.id]
    held, done = threading.Event(), threading.Event()

    def hold():
        with worker.lock:
            held.set()
            done.wait(20)

    t = threading.Thread(target=hold)
    t.start()
    try:
        held.wait(5)
        with Client(server.endpoint, 3.0) as c:
            assert c.caps(dev.id).channels["rx"] == 2
            assert c.listing()["devices"][0]["busy"]
    finally:
        done.set()
        t.join()


def test_giving_back_a_wedged_radio_does_not_wait_for_it(server, monkeypatch):
    monkeypatch.setattr(settings.server, "CLOSE_WAIT", 0.1)
    worker, _ = server.open_device("sim")
    real, release = worker.close, threading.Event()
    monkeypatch.setattr(worker, "close", lambda: (release.wait(20), real()))
    started = time.monotonic()
    server._give_back("unit", worker)
    assert time.monotonic() - started < 5 and worker.id not in server.workers
    release.set()


# --- one status, one matching --- #
def test_a_relay_reports_chains_and_serial_like_the_server(server, dev):
    worker = server.workers[dev.id]
    worker.unit = pysdrlib.devices.DeviceInfo("sim", "Sim A", "AAA", 0, {})
    with Server("tcp://127.0.0.1:0", lease=0) as relay:
        near = relay.relay(server.endpoint, dev.id, control=False)
        far, here = worker.status(), near.status()
        assert here["serial"] == "AAA" and here["chains"] == far["chains"]
        assert set(here) - set(far) == {"lost"} and not set(far) - set(here)


def test_match_hosted():
    def info(driver, serial=None):
        return pysdrlib.devices.DeviceInfo(driver, driver, serial, 0, {})

    attached = [info("a", "1"), info("a", "2"), info("b"), info("b")]
    assert inventory.match_hosted(attached, [("a-0", "a", "2"), ("b-0", "b", None)]) == [None, "a-0", "b-0", None]
    assert inventory.match_hosted(attached, []) == [None] * 4
    assert inventory.match_hosted(attached, [("a-0", "a", None)]) == ["a-0", None, None, None]


def test_a_served_recording_starts_like_a_controllers_start(server):
    worker, _ = server.open_device("sim")
    worker.device.initialize()
    worker.start()
    with RemoteDevice(server.endpoint, id=worker.id) as view:
        assert len(view.read(4096, timeout=5)) == 4096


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


def test_remote_reads_are_readonly():
    pytest.importorskip("zmq")
    from pysdrlib.remote import protocol
    for method in ("sensors", "get_time", "rx_antenna_info", "get_rx_freq"):
        assert protocol.is_readonly(method)
    assert not protocol.is_readonly("set_time")
