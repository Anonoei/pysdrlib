"""What receiving promises, however the samples get to the program: from a Python driver, from a driver's native queue,
or from a server (over the socket or shared memory, to the controller or a viewer, or through a relay).

Each rig delivers exact samples, so the tests know which ones a read must return. A new way of receiving (an override of
the `_rx_*` hooks, a transport) belongs in RIGS. The viewer tests at the end add programs that watch a hosted radio, at
different points in its life. No hardware, driver library or compiled extension is needed.
"""
import threading
import time

import numpy as np
import pytest

from pysdrlib import Capabilities, Device, Range, err

from support.devices import BY_NAME, fake_lib

RATE = 2e6
FREQ, RETUNED = 100e6, 77e6
TRANSIT = 0.3   # seconds a server gets to publish what was delivered (or changed), and a client to receive it

RIGS = ("python", "native", "zmq", "shm", "zmq-viewer", "shm-viewer", "relay")
SERVED = ("zmq", "shm", "relay")   # the rigs whose radio a server hosts: others can watch it


def ramp(first, count):
    """The samples at stream indices first...: each says where it belongs (exact in int8, the HackRF's format)"""
    i = np.arange(first, first + count)
    return ((i % 101 - 50) / 128 + 1j * (i // 101 % 101 - 50) / 128).astype(np.complex64)


class PythonRadio(Device):
    """A driver without a native queue: `Device`'s own receive hooks, over `_get_samples`"""
    NAME = "PythonRadio"
    CAPS = Capabilities(driver="python-radio", freq=(Range(1e6, 6e9),), rates=(Range(1e6, 20e6),), default_freq=FREQ, default_rate=RATE)

    def __init__(self):
        super().__init__()
        self.arrived = []

    def _open(self):
        pass

    def _close(self):
        pass

    def _set_rx_freq(self, freq, channel=0):
        return freq

    def _set_rx_sample_rate(self, Fs, channel=0):
        return Fs

    def _start_rx(self):
        self.arrived = []

    def _stop_rx(self):
        pass

    def _get_samples(self):
        arrived, self.arrived = self.arrived, []
        return np.concatenate(arrived) if arrived else np.empty(0, dtype=np.complex64)


class Rig:
    """`reader` receives what `deliver` hands the radio; `owner` controls it (the reader itself, unless it is a viewer)"""

    def __init__(self, owner, reader, put, transit=0.0, connect=None):
        self.owner, self.reader, self._put, self.transit = owner, reader, put, transit
        self._connect = connect
        self.sent = 0

    def start(self):
        self.owner.set_rx_sample_rate(RATE)
        self.owner.set_rx_freq(FREQ)
        self.owner.start_rx()
        self.settle()

    def attach(self):
        """Another program starts watching the radio, now"""
        viewer = self._connect()
        self.settle()
        return viewer

    def restart(self, freq=FREQ):
        """The controller stops receiving, tunes, and starts again: a new stream, from index 0"""
        self.owner.stop_rx()
        self.owner.set_rx_freq(freq)
        self.owner.start_rx()
        self.sent = 0
        self.settle()

    def settle(self):
        """Wait for what was delivered or changed to reach the reader's machine, without calling the reader"""
        time.sleep(self.transit)

    def deliver(self, count):
        """The radio delivering the next `count` samples"""
        self._put(ramp(self.sent, count))
        self.sent += count
        self.settle()

    @property
    def retune_settle(self):
        """Samples after a retune that are skipped as still settling"""
        caps = self.reader.caps
        return int(caps.retune_settle * RATE) + int(caps.retune_samples)

    def check(self, x, meta, index):
        assert meta.index == index
        np.testing.assert_array_equal(x, ramp(index, len(x)))


def _served(worker, spec):
    """Deliveries to a server's hosted radio (between two looks of its pump, as the extension's queue allows)"""
    def put(samples):
        with worker.lock:
            worker.device.device.deliver(spec.encode(samples))
    return put


@pytest.fixture(params=RIGS)
def rig(request, monkeypatch):
    kind = request.param
    if kind == "python":
        sdr = PythonRadio()
        sdr.open()
        yield Rig(sdr, sdr, lambda x: sdr.arrived.append(x))
        sdr.close()
        return

    spec = BY_NAME["hackrf"]
    monkeypatch.setattr(spec.device_module, "lib", fake_lib(spec))
    if kind == "native":
        sdr = spec.device_class()
        sdr.open()
        sdr.stall_timeout = None
        yield Rig(sdr, sdr, lambda x: sdr.device.deliver(spec.encode(x)))
        sdr.close()
        return

    pytest.importorskip("zmq")
    from pysdrlib.remote import RemoteDevice, Server
    transport = "shm" if kind.startswith("shm") else "zmq"
    opened, servers = [], []
    def serve(**kwargs):
        servers.append(Server("tcp://127.0.0.1:0", lease=0, **kwargs).__enter__())
        return servers[-1]
    def client(server, **kwargs):
        d = RemoteDevice(server.endpoint, transport=transport, **kwargs)
        d.open()
        opened.append(d)
        return d
    try:
        if kind == "relay":
            far = serve(devices=[spec.name], shm=False)
            near = serve()
            relayed = near.relay(far.endpoint, open=spec.name, timeout=1.0)
            hosted = next(iter(far.workers.values()))
            owner = reader = client(near, id=relayed.id)
            owner.claim()
            watch = lambda: client(near, id=relayed.id)
        else:
            server = serve(devices=[spec.name])
            hosted, _ = server.open_device(spec.name)
            owner = client(server, id=hosted.id)
            owner.claim()
            watch = lambda: client(server, id=hosted.id)
            # (a viewer who attaches before the radio receives: what it knows of it is old by the time it reads)
            reader = watch() if kind.endswith("viewer") else owner
        hosted.device.stall_timeout = None   # samples come only when a test delivers them
        yield Rig(owner, reader, _served(hosted, spec), TRANSIT, watch)
        assert (reader._receiver.kind == "shm") == (transport == "shm")
    finally:
        for d in reversed(opened):
            if d.state["open"]:   # (a test may have closed it)
                d.close()
        for server in reversed(servers):
            server.__exit__(None, None, None)


@pytest.fixture
def started(rig):
    rig.start()
    return rig


def test_wait_available_counts_what_has_arrived(started):
    """Without waiting: what a program (a relay, a recorder catching up) is told is queued"""
    started.deliver(1000)
    assert started.reader.wait_available(0) == 1000
    started.deliver(1000)   # ... also when some already waited to be read
    assert started.reader.wait_available(0) == 2000


def test_reads_return_every_sample_in_order(started):
    started.deliver(1000)
    started.deliver(2000)
    for k in range(3):
        x, m = started.reader.read(1000, timeout=2, meta=True)
        started.check(x, m, 1000 * k)
        assert m.freq == FREQ and m.rate == RATE and not m.gaps


def test_the_first_read_of_the_latest_returns_the_newest(started):
    started.deliver(1000)
    started.deliver(1000)
    x, m = started.reader.read(100, timeout=2, meta=True, latest=True)
    started.check(x, m, 1900)
    assert m.discarded == 1900


def test_the_latest_includes_what_arrived_since_samples_were_last_taken_in(started):
    started.deliver(1000)
    started.reader.read(100, timeout=2)   # the rest of these wait, older than what follows
    started.deliver(1000)
    x, m = started.reader.read(100, timeout=2, meta=True, latest=True)
    started.check(x, m, 1900)
    assert m.discarded == 1800


def test_the_latest_is_never_from_before_a_retune_that_has_arrived(started):
    started.deliver(1000)
    started.owner.set_rx_freq(RETUNED)
    started.settle()
    with pytest.raises(err.Timeout):   # nothing newer than the retune yet
        started.reader.read(100, timeout=0.3, latest=True)
    started.deliver(started.retune_settle + 1000)
    x, m = started.reader.read(100, timeout=2, meta=True, latest=True)
    started.check(x, m, started.sent - 100)
    assert m.freq == RETUNED


def test_a_flushed_retune_leaves_only_what_follows_it(started):
    started.deliver(1000)
    started.owner.set_rx_freq(RETUNED, flush=True)
    started.settle()
    started.deliver(started.retune_settle + 1000)
    x, m = started.reader.read(100, timeout=2, meta=True)
    started.check(x, m, 1000 + started.retune_settle)
    assert m.freq == RETUNED


def test_flush_discards_what_has_arrived(started):
    started.deliver(1000)
    started.reader.read(100, timeout=2)
    started.deliver(1000)
    assert started.reader.flush() == 1900
    started.deliver(500)
    x, m = started.reader.read(500, timeout=2, meta=True)
    started.check(x, m, 2000)


def test_a_retune_right_after_a_flush_is_an_event(started):
    started.deliver(1000)
    started.reader.read(100, timeout=2)
    started.reader.flush()
    started.owner.set_rx_freq(RETUNED)
    started.settle()
    started.deliver(1000)
    x, m = started.reader.read(1000, timeout=2, meta=True)
    started.check(x, m, 1000)
    assert m.freq == RETUNED and [(e.offset, e.kind, e.value) for e in m.events] == [(0, "freq", RETUNED)]


def test_a_flushed_retune_is_not_an_event(started):
    started.deliver(1000)
    started.owner.set_rx_freq(RETUNED, flush=True)
    started.settle()
    started.deliver(started.retune_settle + 1000)
    _, m = started.reader.read(100, timeout=2, meta=True)
    assert not m.events


@pytest.mark.parametrize("count", [100, 2_000_000])
def test_two_channels_read_more_than_the_queues_hold(monkeypatch, count):
    """The channels' queues fill together, each with half a second here: a read of two seconds loses nothing"""
    spec = BY_NAME["uhd"]
    monkeypatch.setattr(spec.device_module, "lib", fake_lib(spec))
    sdr = spec.device_class()
    sdr.open()
    sdr.stall_timeout = None
    sdr.set_rx_sample_rate(1e6)
    sdr.start_rx(channels=(0, 1))
    device, sent = sdr.device, [0]
    wait_and_read = device.read_rx_into

    def while_time_passes(out, timeout, slot=0):
        ring = device._rings[slot]
        while ring.available < min(len(out), 400_000):   # what a read waits for arrives, for every channel
            device.deliver(spec.encode(ramp(sent[0], 10_000)))
            sent[0] += 10_000
        return wait_and_read(out, timeout, slot)
    device.read_rx_into = while_time_passes
    x, metas = sdr.read((count), timeout=30, meta=True, channel=(0, 1), on_drop="raise")
    expected = ramp(0, count)
    for row, m in zip(x, metas):
        assert m.index == 0 and m.count == count and not m.gaps
        np.testing.assert_allclose(row, expected, atol=spec.atol)
    sdr.close()


def test_get_samples_returns_everything_across_a_retune_and_a_read(started):
    started.deliver(1000)
    started.owner.set_rx_freq(RETUNED)
    started.settle()
    x = started.reader.get_samples()
    np.testing.assert_array_equal(x, ramp(0, 1000))
    started.deliver(1000)
    started.reader.read(100, timeout=2)
    np.testing.assert_array_equal(started.reader.get_samples(), ramp(1100, 900))


@pytest.mark.parametrize("read_first", [False, True])
def test_what_get_samples_returned_is_not_reported_lost_by_the_next_read(started, read_first):
    started.deliver(1000)
    taken = 0
    if read_first:
        started.reader.read(100, timeout=2)
        taken = 100
    np.testing.assert_array_equal(started.reader.get_samples(), ramp(taken, 1000 - taken))
    started.deliver(1000)
    x, m = started.reader.read(1000, timeout=2, meta=True, on_drop="raise")
    started.check(x, m, 1000)
    assert not m.gaps and not m.discarded


@pytest.mark.parametrize("latest", [False, True])
def test_reading_a_radio_that_is_not_receiving_says_so(rig, latest):
    with pytest.raises(err.NotStreaming):
        rig.reader.read(100, timeout=2, latest=latest)


# --- viewers: programs watching a hosted radio, that learn what its controller does from the stream --- #
served = pytest.mark.parametrize("rig", SERVED, indirect=True)


@served
def test_a_viewer_joining_mid_stream_starts_there(started):
    started.deliver(1000)
    started.owner.set_rx_freq(RETUNED)
    started.deliver(1000)
    viewer = started.attach()
    started.deliver(1000)
    x, m = viewer.read(500, timeout=2, meta=True)
    started.check(x, m, 2000)
    assert m.freq == RETUNED and m.rate == RATE and not m.events
    x, m = viewer.read(500, timeout=2, meta=True)
    started.check(x, m, 2500)
    assert not m.gaps


@served
def test_a_viewer_joining_mid_stream_gets_the_newest(started):
    started.deliver(1000)
    viewer = started.attach()
    started.deliver(1000)
    started.deliver(1000)
    x, m = viewer.read(100, timeout=2, meta=True, latest=True)
    started.check(x, m, 2900)
    assert m.freq == FREQ


@served
def test_a_viewer_is_shown_where_a_retune_fell(started):
    viewer = started.attach()
    started.deliver(1000)
    started.owner.set_rx_freq(RETUNED)
    started.settle()
    started.deliver(1000)
    x, m = viewer.read(2000, timeout=2, meta=True)
    started.check(x, m, 0)
    assert m.freq == FREQ and [(e.offset, e.kind, e.value) for e in m.events] == [(1000, "freq", RETUNED)]
    started.deliver(100)
    _, m = viewer.read(100, timeout=2, meta=True)
    assert m.freq == RETUNED and not m.events


@served
def test_a_viewer_follows_a_new_sample_rate(started):
    viewer = started.attach()
    started.deliver(1000)
    viewer.read(1000, timeout=2)
    started.owner.set_rx_sample_rate(4e6)
    started.settle()
    started.deliver(1000)
    _, m = viewer.read(1000, timeout=2, meta=True)
    assert m.rate == 4e6


@served
def test_every_viewer_gets_the_same_samples(started):
    first = started.attach()
    started.deliver(1000)
    second = started.attach()
    started.deliver(1000)
    for viewer, index in ((started.owner, 0), (first, 0), (second, 1000)):
        x, m = viewer.read(2000 - index, timeout=2, meta=True)
        started.check(x, m, index)


@served
def test_a_viewer_leaving_does_not_disturb_the_others(started):
    stays, leaves = started.attach(), started.attach()
    started.deliver(1000)
    leaves.read(100, timeout=2)
    leaves.close()
    started.deliver(1000)
    for d in (started.owner, stays):
        x, m = d.read(2000, timeout=2, meta=True)
        started.check(x, m, 0)
        assert not m.gaps


@served
@pytest.mark.parametrize("latest", [False, True])
def test_a_viewer_reads_what_was_left_then_hears_that_the_radio_stopped(started, latest):
    viewer = started.attach()
    viewer.stall_timeout = 0.5   # how long without samples before it asks the server why
    started.deliver(1000)
    started.owner.stop_rx()
    started.settle()
    x, m = viewer.read(100, timeout=5, meta=True, latest=latest)
    started.check(x, m, 900 if latest else 0)
    with pytest.raises(err.NotStreaming):
        viewer.read(2000, timeout=5, latest=latest)


@served
@pytest.mark.parametrize("latest", [False, True])
def test_a_viewer_gets_nothing_of_the_last_stream_after_a_restart(started, latest):
    viewer = started.attach()
    started.deliver(1000)
    viewer.read(100, timeout=2)   # the rest wait unread across the restart
    started.restart(RETUNED)
    started.deliver(1000)
    x, m = viewer.read(100, timeout=2, meta=True, latest=latest)
    started.check(x, m, 900 if latest else 0)
    assert m.freq == RETUNED and not m.gaps


@served
def test_a_viewer_joining_while_the_radio_is_stopped_reads_the_next_stream(started):
    started.deliver(1000)
    started.owner.stop_rx()
    viewer = started.attach()
    with pytest.raises(err.NotStreaming):
        viewer.read(100, timeout=2)
    started.owner.set_rx_freq(RETUNED)
    started.owner.start_rx()
    started.sent = 0
    started.settle()
    started.deliver(1000)
    x, m = viewer.read(1000, timeout=2, meta=True)
    started.check(x, m, 0)
    assert m.freq == RETUNED


@served
def test_a_viewer_can_take_over_from_a_controller_that_leaves(started):
    viewer = started.attach()
    viewer.stall_timeout = 0.5
    started.deliver(1000)
    viewer.read(1000, timeout=2)
    started.owner.release()   # which stops what it started
    started.settle()
    with pytest.raises(err.NotStreaming):
        viewer.read(100, timeout=5)
    viewer.claim()
    started.owner = viewer
    viewer.set_rx_freq(RETUNED)
    viewer.start_rx()
    started.sent = 0
    started.settle()
    started.deliver(1000)
    x, m = viewer.read(1000, timeout=2, meta=True)
    started.check(x, m, 0)
    assert m.freq == RETUNED


def test_get_samples_waits_up_to_its_timeout_for_the_first_samples(started):
    before = time.monotonic()
    assert not len(started.reader.get_samples(timeout=0.05))
    assert time.monotonic() - before >= 0.04
    later = threading.Timer(0.1, started.deliver, (1000,))
    later.start()
    try:
        x = started.reader.get_samples(timeout=5)
    finally:
        later.join()
    assert time.monotonic() - before < 4
    np.testing.assert_array_equal(x, ramp(0, len(x)))
    assert len(x)
