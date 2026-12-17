"""Ownership, restarts, relays and client arguments of a remote device, each where it once went wrong (the sim device)"""
import gc
import signal
import subprocess
import sys
import threading
import time
import weakref

import numpy as np
import pytest

zmq = pytest.importorskip("zmq")

import pysdrlib
from support import signals
from pysdrlib import err
from pysdrlib.remote import Client, RemoteDevice, Server
from pysdrlib.remote import cli, control, protocol
from pysdrlib.remote import server as server_mod
from pysdrlib import sim as sim_mod

SIM = {"realtime": True, "block_samples": 8192}
posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shared memory")
TRANSPORTS = ["zmq", pytest.param("shm", marks=posix)]


@pytest.fixture
def server():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0, allow_tx=True) as s:
        yield s


@pytest.fixture
def opened():
    """`opened(RemoteDevice(...))` opens it, and whatever is still open at the end is closed. A test with a server of its
    own calls `opened.close_all()` while that still runs: closing against a stopped one waits out the timeout"""
    made = []
    def make(dev, **kwargs):
        dev.open(**kwargs)
        made.append(dev)
        return dev
    def close_all():
        for dev in reversed(made):
            if dev.state["open"]:
                try:
                    dev.close()
                except (err.Error, TimeoutError):
                    pass
    make.close_all = close_all
    yield make
    close_all()


def controller(opened, server, transport="zmq", rate=2e6, **kw):
    dev = opened(RemoteDevice(server.endpoint, "sim", transport=transport, **kw))
    dev.initialize(freq=100e6, rate=rate)
    return dev


def wait_for(condition, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def attached(monkeypatch, *units):
    monkeypatch.setattr(server_mod.devices, "find", lambda *a, **k: list(units))


UNIT = pysdrlib.devices.DeviceInfo("sim", "Sim A", "AAA", open_args={"serial": "AAA"})


# --- what a client may say about the unit to open --- #
class TestUnitArguments:
    @pytest.mark.parametrize("dtype", ["uhd", "b210", "x310", "x410"])
    @pytest.mark.parametrize("kwargs", [
        {"addr": "192.0.2.1,fpga=/tmp/x.bit"}, {"serial": "X,fw=/etc/passwd"}, {"serial_number": "a=b"},
        {"addr": ["192.0.2.1"]}, {"serial": 5}, {"serial": "a\nb"}, {"index": "0,fpga=x"}, {"index": -1},
    ])
    def test_a_value_that_would_add_device_arguments_is_refused(self, dtype, kwargs, monkeypatch):
        monkeypatch.setattr(server_mod.devices, "get", lambda name: pytest.fail("it reached the driver"))
        s = Server("tcp://127.0.0.1:0")
        try:
            with pytest.raises(err.InvalidValue):
                s.open_device(dtype, kwargs=kwargs, client=True)
        finally:
            s.stop()

    def test_also_for_an_argument_the_operator_allowed_on_the_constructor(self):
        s = Server("tcp://127.0.0.1:0", client_args={"uhd": ["addr"]})
        try:
            with pytest.raises(err.InvalidValue, match="addr"):
                s._vet("uhd", init_kwargs={"addr": "x,fpga=y"})
        finally:
            s.stop()

    @pytest.mark.parametrize("dtype, passed", [
        ("uhd", [{"serial": "30AD123"}, {"serial": "00000001"}, {"addr": "192.168.10.2"}, {"addr": "usrp-1.local"},
                 {"addr": "fe80::1"}, {"serial": None}]),
        ("rtl_sdr", [{"index": 0}]),   # (uhd's `open` takes no index)
    ])
    def test_serials_indexes_and_addresses_pass(self, dtype, passed):
        pytest.importorskip(f"pysdrlib.{dtype}", exc_type=ImportError)
        s = Server("tcp://127.0.0.1:0")
        try:
            for kwargs in passed:
                s._vet(dtype, kwargs=kwargs)
        finally:
            s.stop()

    def test_when_the_server_picks_the_radio_too(self, server, monkeypatch):
        attached(monkeypatch, UNIT)
        with pytest.raises(err.InvalidValue, match="addr|may not pass"):
            RemoteDevice(server.endpoint, "sim", need={"rate": 1e6}).open(addr="x,fpga=y")
        with pytest.raises(err.InvalidValue, match="serial"):
            RemoteDevice(server.endpoint, "sim", need={"rate": 1e6}).open(serial="x,fpga=y")
        assert not server.workers

    def test_the_command_line_keeps_a_serial_as_text(self):
        assert cli.parse_setting("serial=00000001") == ("serial", "00000001")
        assert cli.parse_setting("addr=none") == ("addr", None)
        assert cli.parse_setting("index=2") == ("index", 2)


class TestOpenArgumentsWhenChoosing:
    def test_they_reach_the_radio_chosen(self, server, monkeypatch, opened):
        attached(monkeypatch, UNIT)
        dev = opened(RemoteDevice(server.endpoint, "sim", need={"rate": 1e6}), transmit=True, serial="AAA")
        assert server.workers[dev.id].device.transmit

    @pytest.mark.parametrize("kwargs, match", [({"path": "/etc/passwd"}, "may not pass"), ({"serial": "BBB"}, "another radio")])
    def test_one_that_cannot_be_used_is_refused(self, server, monkeypatch, kwargs, match):
        attached(monkeypatch, UNIT)
        with pytest.raises(err.InvalidValue, match=match):
            RemoteDevice(server.endpoint, "sim", need={"rate": 1e6}).open(**kwargs)
        assert not server.workers

    def test_a_radio_open_already_takes_none(self, server, monkeypatch):
        attached(monkeypatch)
        worker, _ = server.open_device("sim", init_kwargs=SIM)
        with pytest.raises(err.NoDevice, match="takes no open"):
            RemoteDevice(server.endpoint, "sim", need={"rate": 1e6}).open(transmit=True)
        assert worker.token is None


# --- ownership --- #
def test_a_slow_open_does_not_expire_another_controllers_lease(monkeypatch, opened):
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=1.0) as s:
        first = controller(opened, s)
        real = sim_mod.Device._open
        def slow(self, *args, **kwargs):
            time.sleep(1.6)
            return real(self, *args, **kwargs)
        monkeypatch.setattr(sim_mod.Device, "_open", slow)
        opened(RemoteDevice(s.endpoint, "sim", timeout=10))
        time.sleep(0.5)
        assert s.workers[first.id].token == first.token is not None
        opened.close_all()


class TestLostControl:
    @pytest.fixture
    def lost(self, opened):
        """A controller that is transmitting, and the server's worker after it took control away (as a lease expiry does)"""
        with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0.6, allow_tx=True) as s:
            dev = controller(opened, s, init_kwargs={"transmit": True})
            dev.start_tx()
            worker = s.workers[dev.id]
            worker.release()
            yield s, dev, worker
            opened.close_all()

    def test_the_heartbeat_finds_out(self, lost):
        _, dev, _ = lost
        assert wait_for(lambda: not dev.is_controller, 3)
        dev._state["tx"] = True
        with pytest.raises(err.NotController):
            dev.write(np.zeros(1000, np.complex64), timeout=1)

    def test_claim_takes_it_back(self, lost):
        _, dev, worker = lost
        dev._beat_stop.set()
        dev._beat.join()
        dev.claim()
        assert worker.token == dev.token is not None
        assert dev.set_rx_freq(101e6) == 101e6

    def test_claim_says_when_someone_else_has_it(self, lost):
        _, dev, worker = lost
        dev._beat_stop.set()
        dev._beat.join()
        worker.claim("other")
        with pytest.raises(err.Busy):
            dev.claim()
        assert not dev.is_controller

    def test_a_refused_call_drops_the_token(self, lost):
        _, dev, _ = lost
        dev._beat_stop.set()
        dev._beat.join()
        with pytest.raises(err.NotController):
            dev.set_rx_freq(101e6)
        assert not dev.is_controller

    @pytest.mark.parametrize("how", ["close", "detach"])
    def test_leaving_does_not_raise(self, lost, how):
        _, dev, _ = lost
        dev._beat_stop.set()
        dev._beat.join()
        getattr(dev, how)()
        assert not dev.state["open"]


class TestOpenAgain:
    def test_after_close(self, server, opened):
        dev = controller(opened, server)
        dev.start_rx()
        dev.read(4096, timeout=5)
        dev.close()
        dev.open()
        dev.initialize(freq=100e6, rate=2e6)
        dev.start_rx()
        assert len(dev.read(4096, timeout=5)) == 4096

    def test_a_failed_open_leaves_nothing_hosted_and_can_be_tried_again(self, opened):
        with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0, shm=False) as s:
            dev = RemoteDevice(s.endpoint, "sim", transport="shm")
            with pytest.raises(err.NotSupported):
                dev.open()
            assert wait_for(lambda: not s.workers) and dev.id is None and not dev.is_controller
            dev.transport = "auto"
            opened(dev)
            assert dev.is_controller
            opened.close_all()


# --- streams that start again --- #
@pytest.mark.parametrize("transport", TRANSPORTS)
class TestRestart:
    def test_two_channels_restart_cleanly(self, server, opened, transport):
        dev = controller(opened, server, transport, init_kwargs={"channels": 2})
        for _ in range(6):
            dev.start_rx(channels=(0, 1))
            _, metas = dev.read(200_000, timeout=5, meta=True, channel=(0, 1))
            assert [m.dropped for m in metas] == [0, 0]
            assert (dev._receiver.kind == "shm") == (transport == "shm")
            dev.stop_rx()

    def test_what_was_changed_while_idle_does_not_reach_the_next_stream(self, server, opened, transport):
        dev = controller(opened, server, transport)
        view = opened(RemoteDevice(server.endpoint, id=dev.id, transport=transport))
        dev.find_gain(count=1 << 19, confirm=1 << 19)   # (its flush leaves a point far into a stream)
        dev.start_rx()
        _, m = view.read(4096, timeout=5, meta=True)
        assert m.discarded == 0 and m.index == 0

    def test_a_viewer_keeps_the_new_streams_first_changes(self, server, opened, transport):
        dev = controller(opened, server, transport)
        view = opened(RemoteDevice(server.endpoint, id=dev.id, transport=transport))
        time.sleep(0.2)
        for _ in range(3):
            dev.start_rx()
            _, m = view.read(4096, timeout=5, meta=True)
            assert m.index == 0 and m.hw_time is not None
            view.read(200_000, timeout=5)
            dev.stop_rx()
            time.sleep(0.1)
            view.flush()

    def test_a_viewer_is_told_what_changed_while_stopped(self, server, opened, transport):
        dev = controller(opened, server, transport)
        dev.start_rx()
        view = opened(RemoteDevice(server.endpoint, id=dev.id, transport=transport))
        view.read(100_000, timeout=5)
        dev.stop_rx()
        dev.set_rx_freq(433e6)
        dev.set_rx_sample_rate(1e6)
        dev.start_rx()
        deadline = time.monotonic() + 5
        while True:
            _, m = view.read(8192, timeout=5, meta=True)
            if m.freq == 433e6 or time.monotonic() > deadline:
                break
        assert (m.freq, m.rate) == (433e6, 1e6)

    def test_a_viewer_of_two_channels_loses_nothing_at_a_start(self, server, opened, transport):
        dev = controller(opened, server, transport, init_kwargs={"channels": 2})
        view = opened(RemoteDevice(server.endpoint, id=dev.id, transport=transport))
        view._rx_channels = (0, 1)
        time.sleep(0.2)
        for _ in range(3):
            dev.start_rx(channels=(0, 1))
            view._state["rx"], view._rx_channels = True, (0, 1)
            _, metas = view.read(50_000, timeout=5, meta=True, channel=(0, 1))
            assert [(m.index, m.dropped) for m in metas] == [(0, 0), (0, 0)]
            dev.stop_rx()
            time.sleep(0.1)
            view.flush()

    def test_start_rx_while_receiving_changes_nothing(self, server, opened, transport):
        dev = controller(opened, server, transport)
        dev.start_rx()
        view = opened(RemoteDevice(server.endpoint, id=dev.id, transport=transport))
        view.read(200_000, timeout=5)
        dev.read(400_000, timeout=5)
        dev.start_rx()
        for d in (view, dev):
            _, m = d.read(200_000, timeout=5, meta=True)
            assert m.dropped == 0 and m.index > 0

    def test_a_read_of_two_channels_across_a_restart_returns(self, server, opened, transport):
        dev = controller(opened, server, transport, init_kwargs={"channels": 2})
        dev.start_rx(channels=(0, 1))
        view = opened(RemoteDevice(server.endpoint, id=dev.id, transport=transport))
        view.read(2_000_000, timeout=10, channel=(0, 1))   # a stream that has got far ...
        result = []
        def read():
            try:
                result.append(view.read(1_000_000, timeout=8, channel=(0, 1)).shape)
            except Exception as e:
                result.append(e)
        reader = threading.Thread(target=read)
        reader.start()
        time.sleep(0.15)
        dev.stop_rx()
        dev.start_rx(channels=(0, 1))                       # ... and starts again in the middle of a read
        started = time.monotonic()
        reader.join(10)
        assert result == [(2, 1_000_000)] and time.monotonic() - started < 4


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("how", ["close", "detach"])
def test_closing_while_another_thread_reads_ends_the_read(server, transport, how):
    for _ in range(3):
        dev = RemoteDevice(server.endpoint, "sim", transport=transport)
        dev.open()
        dev.initialize(freq=100e6, rate=2e6)
        dev.start_rx()
        raised = []
        def read():
            try:
                while True:
                    dev.read(50_000_000)
            except Exception as e:
                raised.append(e)
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        time.sleep(0.2)
        getattr(dev, how)()
        reader.join(5)
        assert not reader.is_alive() and isinstance(raised[0], (err.NotOpen, err.NotStreaming)), raised


# --- transmitting --- #
def test_a_restarted_transmit_stream_owes_no_channel_anything(server, opened, monkeypatch):
    dev = controller(opened, server, init_kwargs={"channels": 2, "transmit": True})
    sent = {0: 0, 1: 0}
    full = [True]
    def tx_write(samples, timeout, slot=0):
        if slot == 1 and full[0]:
            time.sleep(timeout)
            return 0
        sent[slot] += len(samples)
        return len(samples)
    monkeypatch.setattr(dev, "_tx_write", tx_write)
    dev.start_tx(channels=(0, 1))
    x = np.zeros((2, 5000), np.complex64)
    assert dev.write(x, timeout=0.2) == 0 and sent[0] == 5000   # channel 0 took what channel 1 did not
    dev.stop_tx()
    dev.start_tx(channels=(0, 1))
    full[0], sent[0] = False, 0
    assert dev.write(x, timeout=1) == 5000
    assert sent == {0: 5000, 1: 5000}


# --- relays --- #
@pytest.fixture
def relayed(opened):
    """(far server, relay server, a local controller of the relayed radio)"""
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0, shm=False, allow_tx=True) as far:
        with Server("tcp://127.0.0.1:0", lease=0) as near:
            worker = near.relay(far.endpoint, open="sim", timeout=1.0)
            dev = RemoteDevice(near.endpoint, id=worker.id, timeout=3)
            opened(dev)
            dev.claim()
            dev.initialize(freq=100e6, rate=1e6)
            dev.stall_timeout = 0.5
            yield far, near, dev
            if dev.state["open"]:
                dev.detach()
            opened.close_all()


class TestRelay:
    def test_find_gain(self, relayed):
        _, _, dev = relayed
        assert 0 <= dev.find_gain(count=4096) <= 1
        assert 0 <= dev.find_gain(0, 4096) <= 1
        with pytest.raises(err.InvalidValue, match="count"):
            dev.find_gain(count=10**12)

    @staticmethod
    def read_until_it_raises(dev, seconds=10):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            dev.read(50_000, timeout=seconds)

    def test_a_far_device_that_is_gone_is_lost_here(self, relayed):
        far, _, dev = relayed
        dev.start_rx()
        dev.read(50_000, timeout=5)
        def gone(*args, **kwargs):
            raise err.Lost("unplugged")
        next(iter(far.workers.values())).device.read_available = gone
        with pytest.raises(err.Lost, match="gone"):
            self.read_until_it_raises(dev)

    def test_a_far_server_that_stops_is_lost_here(self, relayed):
        far, _, dev = relayed
        dev.start_rx()
        dev.read(50_000, timeout=5)
        far.stop()
        with pytest.raises(err.Lost):
            self.read_until_it_raises(dev)
        with Client(dev.address) as c:
            assert c.list()[0]["health"] == "lost"

    def test_a_restart_reaches_the_programs_here(self, relayed, opened):
        _, near, dev = relayed
        view = opened(RemoteDevice(near.endpoint, id=dev.id))
        time.sleep(0.2)
        for freq in (100e6, 433e6, 868e6):
            dev.set_rx_freq(freq)
            dev.start_rx()
            deadline = time.monotonic() + 5
            while True:
                _, m = view.read(8192, timeout=5, meta=True)
                if m.freq == freq or time.monotonic() > deadline:
                    break
            assert m.freq == freq
            view.read(100_000, timeout=5)
            dev.stop_rx()
            time.sleep(0.6)   # (the relay's watcher sees it)
            view.flush()


# --- a radio goes when the session that opened it does --- #
@pytest.fixture
def short():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0.4) as s:
        yield s


def drop(dev):
    """As a client that was killed: nothing is said to the server, and its sockets close"""
    dev._teardown()
    dev._state.update(open=False, rx=False, tx=False)


@pytest.mark.parametrize("how", [drop, RemoteDevice.detach], ids=["killed", "detached"])
def test_a_device_is_closed_once_its_client_has_gone(short, how):
    dev = pysdrlib.open(f"{short.endpoint}/sim")
    device = short.workers[dev.id].device
    time.sleep(1)
    assert short.workers                    # its client is still there
    how(dev)
    assert wait_for(lambda: not short.workers and not device.state["open"])


def test_a_client_object_dropped_without_close_lets_the_device_go(short):
    dev = pysdrlib.open(f"{short.endpoint}/sim")
    del dev
    gc.collect()
    assert wait_for(lambda: not short.workers)


def test_a_client_object_dropped_while_its_heartbeat_waits_for_an_answer_lets_the_device_go(short, monkeypatch):
    pinging, answer = threading.Event(), threading.Event()
    real = control.Channel.request
    def request(self, op, *args, **kwargs):
        if op == protocol.Op.PING:
            pinging.set()
            answer.wait(5)
        return real(self, op, *args, **kwargs)
    monkeypatch.setattr(control.Channel, "request", request)
    dev = pysdrlib.open(f"{short.endpoint}/sim")
    ref = weakref.ref(dev)
    assert pinging.wait(5)
    del dev
    gc.collect()
    held = ref() is not None
    answer.set()
    assert not held                         # the ping under way doesn't keep it
    assert wait_for(lambda: not short.workers)


def test_a_viewer_keeps_it_until_it_leaves(short, opened):
    dev = pysdrlib.open(f"{short.endpoint}/sim")
    viewer = opened(RemoteDevice(short.endpoint, id=dev.id))
    dev.detach()
    time.sleep(1)
    assert short.workers
    viewer.close()
    assert wait_for(lambda: not short.workers)


def test_a_device_the_operator_hosts_stays(short):
    worker, _ = short.open_device("sim", init_kwargs=SIM)
    sdr = pysdrlib.open(f"{short.endpoint}/{worker.id}", claim=True)
    sdr.detach()
    time.sleep(1)
    assert list(short.workers) == [worker.id]


def exclusive(monkeypatch, server):
    """As real hardware: one `sim` can be open at a time"""
    real = sim_mod.Device._open
    def only_one(self, *args, **kwargs):
        if any(w.device.state["open"] for w in server.workers.values()):
            raise err.NoDevice("Resource busy")
        return real(self, *args, **kwargs)
    monkeypatch.setattr(sim_mod.Device, "_open", only_one)


def test_a_radio_left_by_a_client_goes_to_the_next_at_once(server, monkeypatch, opened):
    exclusive(monkeypatch, server)
    first = pysdrlib.open(f"{server.endpoint}/sim")
    left = server.workers[first.id].device
    drop(first)
    assert wait_for(lambda: not next(iter(server.workers.values())).publisher.subscribers(first.id.encode())
                    and not next(iter(server.workers.values())).publisher.subscribers(b"shm:" + first.id.encode()))
    next(iter(server.workers.values())).release()      # (this server's lease never expires)
    sdr = opened(RemoteDevice(server.endpoint, "sim", init_kwargs={"channels": 2}))
    assert sdr.is_controller and sdr.caps.channels["rx"] == 2 and not left.state["open"] and len(server.workers) == 1


def test_a_radio_the_operator_hosts_is_given_to_a_client_that_asks_for_its_type(server, monkeypatch, opened):
    exclusive(monkeypatch, server)
    worker, _ = server.open_device("sim", init_kwargs=SIM)
    sdr = pysdrlib.open(f"{server.endpoint}/sim")
    assert sdr.id == worker.id and sdr.is_controller
    sdr.detach()
    assert not worker.transient


def test_a_radio_in_use_is_named(server, monkeypatch):
    attached(monkeypatch, UNIT)
    server.scan()
    exclusive(monkeypatch, server)
    worker, _ = server.open_device("sim", init_kwargs=SIM, unit=UNIT, controlled=True)
    with pytest.raises(err.Busy, match=f"in use on this server, as {worker.id}.*Resource busy"):
        pysdrlib.open(f"{server.endpoint}/sim")


CLIENT = """
import faulthandler, sys, time, pysdrlib
faulthandler.dump_traceback_later(25)   # (where it was, if it hangs: the test reports what the child wrote)
sdr = pysdrlib.open(f"{sys.argv[1]}/sim")
sdr.start_rx()
sdr.read(4096, timeout=5)
print("ready", flush=True)
if sys.argv[2] == "wait":
    time.sleep(60)
elif sys.argv[2] == "raise":
    raise RuntimeError("the script failed")
"""


def run_client(endpoint, how="wait"):
    process = subprocess.Popen([sys.executable, "-c", CLIENT, endpoint, how], stdout=subprocess.PIPE, text=True,
                               **signals.popen_options())
    assert process.stdout.readline() == "ready\n"
    return process


@pytest.mark.parametrize("how", ["end", "raise"] + ([] if sys.platform == "win32" else ["SIGINT", "SIGTERM", "SIGHUP"]))
def test_a_client_process_closes_its_session_however_it_ends(how):
    # no lease expiry to speak of: only the client's own close can free it in time
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=60) as s:
        process = run_client(s.endpoint, "wait" if how.startswith("SIG") else how)
        if how.startswith("SIG"):
            process.send_signal(getattr(signal, how))
        process.wait(30)
        assert wait_for(lambda: not s.workers)


def test_a_killed_client_process_loses_its_device(short):
    process = run_client(short.endpoint)
    process.kill()
    process.wait(30)
    assert wait_for(lambda: not short.workers)


def test_a_type_clients_may_not_open_is_not_handed_over(monkeypatch):
    with Server("tcp://127.0.0.1:0", lease=0) as s:
        worker, _ = s.open_device("sim", init_kwargs=SIM)
        monkeypatch.setattr(s, "types", lambda: [])
        with pytest.raises(err.NoDevice, match="cannot open"):
            RemoteDevice(s.endpoint, "sim").open()
        assert worker.token is None and list(s.workers) == [worker.id]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_sigterm_with_nothing_open_ends_the_process_as_before():
    code = ("import os, signal, pysdrlib\n"
            "sdr = pysdrlib.open('sim'); sdr.close()\n"
            "try:\n    os.kill(os.getpid(), signal.SIGTERM)\n"
            "except SystemExit:\n    pass\n"
            "raise RuntimeError('still here')")
    assert subprocess.run([sys.executable, "-c", code], timeout=30).returncode == -signal.SIGTERM


def test_a_heartbeat_answered_during_close_is_not_control_lost(server, monkeypatch):
    sdr = pysdrlib.open(f"{server.endpoint}/sim")
    lost, real = [], sdr._c2.request
    def request(op, **kwargs):
        res = real(op, **kwargs)
        if op == "close":       # the heartbeat now hears there is no such device
            sdr._lost_control(kwargs["token"], err.NoDevice("gone"))
        return res
    monkeypatch.setattr(sdr._c2, "request", request)
    monkeypatch.setattr(sdr.log, "warning", lambda *args: lost.append(args))
    sdr.close()
    assert not lost and not server.workers


def test_a_device_opened_beside_a_relay_does_not_take_its_id():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0, shm=False) as far:
        with Server("tcp://127.0.0.1:0", lease=0) as near:
            relay = near.relay(far.endpoint, open="sim", timeout=1.0)
            own, _ = near.open_device("sim", init_kwargs=SIM)
            assert own.id != relay.id and near.workers[relay.id] is relay and len(near.workers) == 2


THREADED = """
import sys, threading, time, pysdrlib
sdr = pysdrlib.open("sim")
sdr.start_rx()
real = sdr._close
sdr._close = lambda: (real(), print("closed", flush=True))
def read():
    while True:
        try:
            sdr.read(4096, timeout=5)
        except Exception:
            time.sleep(0.05)
threading.Thread(target=read, daemon=False).start()
print("ready", flush=True)
time.sleep(60)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_a_signal_ends_a_process_with_other_threads_after_closing(name):
    p = subprocess.Popen([sys.executable, "-c", THREADED], stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline() == "ready\n"
        p.send_signal(getattr(signal, name))
        out, _ = p.communicate(timeout=20)
        assert "closed" in out and p.returncode == -getattr(signal, name)
    finally:
        p.kill()


@pytest.mark.parametrize("blocks", [1, 20])
def test_what_was_written_is_sent_before_a_drained_stop(server, opened, blocks):
    """A `write` returns once its blocks are on their way: `stop_tx(drain=True)` waits for them too"""
    dev = controller(opened, server, init_kwargs={"transmit": True}, rate=1e6)
    worker = server.workers[dev.id]
    dev.set_tx_sample_rate(1e6)
    for _ in range(2):   # (and again, on a restarted stream)
        before = worker.counters["tx_samples"]
        dev.start_tx()
        zeros = np.zeros(100_000, np.complex64)
        written = sum(dev.write(zeros) for _ in range(blocks))
        dev.stop_tx(drain=True)
        assert worker.counters["tx_samples"] - before == written, (worker.counters, worker.tx_refused)
        assert not worker.tx_refused
    assert "block" not in (dev.start_tx(), dev.get_tx_stats(), dev.stop_tx())[1]


def test_blocks_of_a_stopped_transmit_are_not_the_next_ones(server, opened):
    dev = controller(opened, server, init_kwargs={"transmit": True}, rate=1e6)
    worker = server.workers[dev.id]
    dev.set_tx_sample_rate(1e6)
    dev.start_tx()
    zeros = np.zeros(100_000, np.complex64)
    for _ in range(20):
        dev.write(zeros)
    dev.stop_tx()   # at once: some are still on their way
    before = worker.counters["tx_samples"]
    dev.start_tx()
    dev.write(zeros[:1000])
    dev.stop_tx(drain=True)
    assert worker.counters["tx_samples"] - before == 1000, (worker.counters, worker.tx_refused)


def test_a_block_being_written_does_not_go_on_into_the_next_transmit(server, opened):
    dev = controller(opened, server, init_kwargs={"transmit": True}, rate=1e6)
    worker = server.workers[dev.id]
    dev.set_tx_sample_rate(1e6)
    write, writing = worker.device.write, threading.Event()
    def slow(*args, **kwargs):
        done = write(*args, **kwargs)
        writing.set()
        time.sleep(0.2)   # (the server's TX thread is between two pieces of the block when the stream is stopped)
        return done
    worker.device.write = slow
    pieces = []
    dev.start_tx()
    dev.write(np.zeros(100_000, np.complex64))
    assert writing.wait(5)
    dev.stop_tx()
    worker.device.write = lambda samples, **kwargs: pieces.append(len(samples)) or write(samples, **kwargs)
    dev.start_tx()
    dev.write(np.zeros(1000, np.complex64))
    dev.stop_tx(drain=True)
    assert sum(pieces) == 1000, pieces
