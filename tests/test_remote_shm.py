"""Several clients on one radio through shared memory (pysdrlib.shm), against a server hosting the simulated device.

The simulated device's tone is phase-continuous, so the sample at a stream index is the same for every client: what
two clients read at the same index must be equal, however and whenever they got it.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

import pysdrlib
from pysdrlib import err
from pysdrlib import shm
from pysdrlib.remote import Server

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="ZeroMQ has no ipc:// transport on Windows")


def segments():
    """The shared-memory segments pysdrlib has made that are still there"""
    try:
        return sorted(f.name for f in Path("/dev/shm").iterdir() if f.name.startswith("psdr-"))
    except FileNotFoundError:
        return []


@pytest.fixture
def made(monkeypatch):
    """The names of the segments made in this test: only those are its to check (pytest -n runs other tests that make
    and remove theirs in /dev/shm at the same time)"""
    names = []
    init = shm.ShmWriter.__init__

    def recording(self, *args, **kwargs):
        init(self, *args, **kwargs)
        names.append(self.name)
    monkeypatch.setattr(shm.ShmWriter, "__init__", recording)
    return names


@pytest.fixture
def server(tmp_path, made):
    with Server(f"ipc://{tmp_path}/c2", devices=["sim"], lease=0) as s:
        yield s
    assert not set(made) & set(segments()), "the server left shared memory behind"


def open_sim(server, realtime=True, **kw):
    """The simulated device on the server: paced like a radio (so clients read near each other), or flooding"""
    dev = pysdrlib.device("remote", server.endpoint, "sim", init_kwargs={"realtime": realtime, "block_samples": 8192}, **kw)
    dev.open()
    return dev


def view(server, device_id, **kw):
    dev = pysdrlib.device("remote", server.endpoint, id=device_id, **kw)
    dev.open()
    return dev


def collect(dev, blocks, count=4096):
    """{stream index: sample} of `blocks` reads"""
    got = {}
    for _ in range(blocks):
        x, m = dev.read(count, timeout=5, meta=True)
        got.update(zip(range(m.index, m.index + count), x.tolist()) if not m.gaps else ())
    return got


def catch_up(ctl, viewers, count=4096):
    """Viewers read from where each joined (its subscription takes a moment to reach the server: one that joined later
    starts later), the controller from the stream's start: bring all of them up to the one furthest on, so they read the
    same stretch"""
    at = {dev: dev.read(count, timeout=5, meta=True)[1].index for dev in (ctl, *viewers)}
    start = max(at.values())
    for dev, index in at.items():
        while index + count < start:
            index = dev.read(count, timeout=5, meta=True)[1].index


class TestTransport:
    def test_a_local_client_uses_shared_memory(self, server):
        dev = open_sim(server)
        try:
            dev.initialize(freq=100e6, rate=10e6)
            dev.start_rx()
            assert (dev._receiver.kind == "shm") and len(dev.read(4096, timeout=5)) == 4096 and list(dev._receiver.rings) == [0]
        finally:
            dev.close()

    def test_the_socket_can_be_chosen(self, server):
        dev = open_sim(server, transport="zmq")
        try:
            dev.initialize(freq=100e6, rate=10e6)
            dev.start_rx()
            assert dev._receiver.kind == "zmq" and len(dev.read(4096, timeout=5)) == 4096 and not getattr(dev._receiver, "rings", None)
        finally:
            dev.close()

    @pytest.mark.parametrize("transport", ["shm", "zmq"])
    def test_a_flush_and_retune_reach_controller_and_viewer(self, server, transport):
        dev = open_sim(server, transport=transport)
        try:
            dev.initialize(freq=100e6, rate=10e6)
            dev.start_rx()
            watcher = view(server, dev.id, transport=transport)
            try:
                dev.read(8192, timeout=5)
                watcher.read(8192, timeout=5)
                dev.set_rx_freq(103e6, flush=True)
                _, m = dev.read(4096, timeout=5, meta=True)
                seen = []   # the viewer reads on (it may be behind) until its blocks are at the new frequency
                for _ in range(200):
                    _, w = watcher.read(4096, timeout=5, meta=True)
                    seen.append(w)
                    if w.freq == 103e6:
                        break
            finally:
                watcher.close()
        finally:
            dev.close()
        assert m.freq == 103e6 and not m.events and m.discarded > 0
        assert seen[-1].freq == 103e6
        # until then its blocks were at the old frequency; the flush skipped the settling there too
        assert all(w.freq == 100e6 for w in seen[:-1]) and seen[-1].index >= m.index - m.discarded

    def test_a_bad_transport_is_refused(self, server):
        with pytest.raises(ValueError):
            pysdrlib.device("remote", server.endpoint, "sim", transport="carrier pigeon")

    def test_shared_memory_can_be_demanded_of_a_server_that_has_none(self, tmp_path):
        with Server(f"ipc://{tmp_path}/c2", devices=["sim"], lease=0, shm=False) as server:
            dev = pysdrlib.device("remote", server.endpoint, "sim", transport="shm")
            with pytest.raises(err.NotSupported):
                dev.open()
            auto = open_sim(server)   # while "auto" takes the socket
            try:
                auto.initialize(freq=100e6, rate=10e6)
                auto.start_rx()
                assert auto._receiver.kind == "zmq" and len(auto.read(4096, timeout=5)) == 4096
            finally:
                auto.close()

    def test_the_server_only_does_the_work_somebody_uses(self, server):
        dev = open_sim(server)
        try:
            dev.initialize(freq=100e6, rate=10e6)
            dev.start_rx()
            dev.read(4096, timeout=5)
            worker = server.workers[dev.id]
            assert worker.publisher.subscribers(b"shm:" + dev.id.encode()) == 1 and not worker.publisher.subscribers(dev.id.encode())
        finally:
            dev.close()


class TestSharing:
    def test_clients_read_the_same_stream_at_their_own_pace(self, server):
        ctl = open_sim(server)
        try:
            ctl.initialize(freq=100e6, rate=2e6)
            ctl.start_rx()
            a, b = view(server, ctl.id), view(server, ctl.id)
            assert (a._receiver.kind == "shm") and (b._receiver.kind == "shm")
            catch_up(ctl, (a, b))
            got_ctl, got_a, got_b = collect(ctl, 30), collect(a, 10), collect(b, 20)
            assert len(server.workers[ctl.id].publisher._rings) == 1                  # one copy, three readers
            assert server.workers[ctl.id].publisher.subscribers(b"shm:" + ctl.id.encode()) == 3
            for x, y in ((got_ctl, got_a), (got_ctl, got_b), (got_a, got_b)):
                common = sorted(set(x) & set(y))
                assert len(common) > 1000 and all(x[i] == y[i] for i in common[::97])
            a.close()
            b.close()
        finally:
            ctl.close()

    def test_a_socket_client_and_a_shared_memory_one_see_the_same_samples(self, server):
        ctl = open_sim(server)
        try:
            ctl.initialize(freq=100e6, rate=2e6)
            ctl.start_rx()
            sock = view(server, ctl.id, transport="zmq")
            time.sleep(0.05)
            got_ctl, got_sock = collect(ctl, 30), collect(sock, 30)
            worker = server.workers[ctl.id]
            assert worker.publisher.subscribers(ctl.id.encode()) == 1 and worker.publisher.subscribers(b"shm:" + ctl.id.encode()) == 1
            common = sorted(set(got_ctl) & set(got_sock))
            assert len(common) > 1000 and all(got_ctl[i] == got_sock[i] for i in common[::97])
            sock.close()
        finally:
            ctl.close()

    def test_a_client_that_leaves_is_forgotten(self, server):
        ctl = open_sim(server)
        try:
            ctl.initialize(freq=100e6, rate=10e6)
            ctl.start_rx()
            v = view(server, ctl.id)
            v.read(4096, timeout=5)
            v.close()
            worker = server.workers[ctl.id]
            for _ in range(20):
                ctl.read(4096, timeout=5)
            assert worker.publisher.subscribers(b"shm:" + ctl.id.encode()) >= 1     # the controller still reads: the topic stays subscribed
        finally:
            ctl.close()

    def test_the_last_subscriber_leaving_is_noticed(self, server):
        ctl = open_sim(server)
        try:
            ctl.initialize(freq=100e6, rate=10e6)
            ctl.start_rx()
            worker, topic = server.workers[ctl.id], b"shm:" + ctl.id.encode()
            ctl.read(4096, timeout=5)
            assert worker.publisher.subscribers(topic) == 1
            v = view(server, ctl.id)
            v.read(4096, timeout=5)
            v.close()
            ctl._sub.close(0)                    # the sole subscriber goes away
            for _ in range(100):
                time.sleep(0.05)   # the worker's thread reads the subscriptions (its socket is its own)
                if not worker.publisher.subscribers(topic):
                    break
            assert not worker.publisher.subscribers(topic)
        finally:
            ctl._sub = None
            ctl.close()

    def test_a_restarted_stream_starts_over_for_everyone(self, server):
        ctl = open_sim(server)
        try:
            ctl.initialize(freq=100e6, rate=10e6)
            ctl.start_rx()
            v = view(server, ctl.id)
            ctl.read(8192, timeout=5)
            v.read(8192, timeout=5)
            first = ctl._receiver.rings[0].name
            ctl.stop_rx()
            ctl.start_rx()
            x, m = ctl.read(4096, timeout=5, meta=True)
            assert m.index == 0 and ctl._receiver.rings[0].name != first            # its own new ring, from its first sample
            for _ in range(200):   # the viewer first reads what it had not yet of the old stream, then follows the new one
                y, mv = v.read(4096, timeout=5, meta=True)
                if v._receiver.rings[0].name == ctl._receiver.rings[0].name:
                    break
            assert v._receiver.rings[0].name == ctl._receiver.rings[0].name and mv.index == 0
            v.close()
        finally:
            ctl.close()


class TestLosingSamples:
    def test_a_client_that_falls_behind_sees_the_loss_and_nothing_torn(self, tmp_path):
        with Server(f"ipc://{tmp_path}/c2", devices=["sim"], lease=0, shm_samples=1 << 15) as server:
            dev = open_sim(server, realtime=False)
            try:
                dev.initialize(freq=100e6, rate=10e6)
                dev.start_rx()
                dev.read(4096, timeout=5)
                time.sleep(0.3)   # the (not real-time) device writes far more than the 32768-sample ring holds
                x, m = dev.read(4096, timeout=5, meta=True)
                assert m.dropped > 0 and m.index > 4096 and len(x) == 4096
                assert np.all(np.abs(x) > 0.49) and np.abs(x).max() <= 0.5 + 1e-3   # still the 0.5 tone, not garbage
            finally:
                dev.close()


class TestFallback:
    def test_a_segment_that_cannot_be_attached_means_the_socket(self, server, monkeypatch):
        """The server is somewhere /dev/shm is not shared: attaching fails, and the client takes blocks over the socket"""
        def refuse(name):
            raise FileNotFoundError(name)
        monkeypatch.setattr(shm, "ShmReader", refuse)
        dev = open_sim(server)
        try:
            dev.initialize(freq=100e6, rate=10e6)
            dev.start_rx()
            assert len(dev.read(4096, timeout=5)) == 4096 and dev._receiver.kind == "zmq"
        finally:
            dev.close()

    def test_a_server_that_cannot_make_a_segment_means_the_socket(self, server, monkeypatch):
        def refuse(*a, **k):
            raise OSError("no room in /dev/shm")
        monkeypatch.setattr(shm, "ShmWriter", refuse)
        dev = open_sim(server)
        try:
            dev.initialize(freq=100e6, rate=10e6)
            dev.start_rx()
            assert len(dev.read(4096, timeout=5)) == 4096 and dev._receiver.kind == "zmq"
        finally:
            dev.close()

    def test_demanding_shared_memory_does_not_fall_back(self, server, monkeypatch):
        monkeypatch.setattr(shm, "ShmReader", lambda name: (_ for _ in ()).throw(FileNotFoundError(name)))
        dev = open_sim(server, transport="shm")
        try:
            dev.initialize(freq=100e6, rate=10e6)
            dev.start_rx()
            with pytest.raises(err.NotSupported):
                dev.read(4096, timeout=5)
        finally:
            dev.close()


class TestAnotherProcess:
    READER = """
import sys, numpy as np
from pysdrlib import shm
r = shm.ShmReader(sys.argv[1])
out = np.empty(1000, np.complex64)
n, first = r.read(out, 0)
print(n, first, out[:n].real.astype(int).tolist()[:5], r.head)
r.close()
"""

    def test_a_process_of_its_own_reads_what_the_server_wrote_and_leaves_the_segment_alone(self):
        writer = shm.ShmWriter(1 << 18, 1)
        name = writer.name   # (destroy forgets it)
        try:
            writer.publish((np.arange(1000) % 1000).astype(np.complex64), 0)
            for _ in range(2):   # and again: the first reader exiting must not have removed it
                out = subprocess.run([sys.executable, "-I", "-c", self.READER, writer.name], capture_output=True, text=True,
                                     timeout=60, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
                assert out.returncode == 0, out.stderr
                assert out.stdout.strip() == "1000 0 [0, 1, 2, 3, 4] 1000", out.stdout
                assert "resource_tracker" not in out.stderr and "leaked" not in out.stderr
        finally:
            writer.destroy()
        assert name not in segments()

    def test_a_segment_that_is_not_there_is_not_found(self):
        with pytest.raises(FileNotFoundError):
            shm.ShmReader("psdr-does-not-exist")


class TestStats:
    def test_a_client_counts_what_it_received_and_what_was_lost(self, tmp_path):
        with Server(f"ipc://{tmp_path}/c2", devices=["sim"], lease=0, shm_samples=1 << 15) as server:
            dev = open_sim(server, realtime=False)
            try:
                dev.initialize(freq=100e6, rate=10e6)
                dev.start_rx()
                dev.read(4096, timeout=5)
                first = dev.stats   # (a flooding device may have lapped the small ring before the first read: dropped can be > 0)
                assert first.samples >= 4096 and first.age is not None
                time.sleep(0.3)    # the flooding device laps the 32768-sample ring again
                x, m = dev.read(4096, timeout=5, meta=True)
                after = dev.stats
                assert m.dropped > 0 and after.dropped >= first.dropped + m.dropped and after.samples > first.samples
            finally:
                dev.close()

    def test_over_the_socket_too(self, server):
        dev = open_sim(server, transport="zmq")
        try:
            dev.initialize(freq=100e6, rate=2e6)
            assert dev.stats.samples == 0 and dev.stats.age is None
            dev.start_rx()
            dev.read(8192, timeout=5)
            st = dev.stats
            assert st.samples >= 8192 and st.dropped == 0 and st.age is not None
        finally:
            dev.close()

    def test_starting_the_stream_again_starts_the_counts_again(self, server):
        dev = open_sim(server)
        try:
            dev.initialize(freq=100e6, rate=2e6)
            dev.start_rx()
            dev.read(8192, timeout=5)
            dev.stop_rx()
            dev.start_rx()
            assert dev.stats.samples < 8192
        finally:
            dev.close()
