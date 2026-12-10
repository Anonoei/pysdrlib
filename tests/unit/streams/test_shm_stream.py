"""Streams in shared memory (pysdrlib.shm): ShmStream publishes, the "shm" driver receives"""
import builtins
import gc
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

import pysdrlib
from pysdrlib import err
from pysdrlib.air import Air
from pysdrlib.base import io as base_io
from pysdrlib.shm import ShmStream, ring, stream

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the ring needs POSIX shared memory semantics here")


def ramp(first, n):
    return (np.arange(first, first + n) % 1_000_000).astype(np.complex64)


@pytest.fixture
def d(tmp_path):
    return str(tmp_path / "streams")


def opened(d, name="t.ch1"):
    sdr = pysdrlib.open("shm", name=name, directory=d)
    sdr.initialize()
    sdr.start_rx()
    return sdr


def read(sdr, n=1000):
    return sdr.read(n, timeout=5, meta=True)


def test_a_streams_serial_is_its_name(d):
    """As `find` lists it, so that what matches a radio by serial (a server's frontends file) matches it once open"""
    with ShmStream("t.ch1", rate=250e3, freq=433.92e6, directory=d):
        with pysdrlib.open("shm", serial="ch1", directory=d) as sdr:
            assert sdr.caps.info["serial"] == "t.ch1"


class TestPublishing:
    def test_the_manifest_says_what_is_published(self, d):
        with ShmStream("t.ch1", rate=250e3, freq=433.92e6, directory=d, bw=200e3) as out:
            m = json.loads((Path(d) / "t.ch1.json").read_text())
            assert m["format"] == stream.FORMAT and m["name"] == "t.ch1" and m["segment"] == out.writer.name
            assert (m["rate"], m["freq"], m["gen"], m["pid"]) == (250e3, 433.92e6, 0, os.getpid())
            assert m["info"] == {"bw": 200e3} and m["wall_time"] is None
            out.publish(ramp(0, 10), 5, wall_time=1.7e9)
            m = stream.read_manifest(out.path)
            assert (m["wall_time"], m["wall_index"]) == (1.7e9, 5)
        assert not (Path(d) / "t.ch1.json").exists()
        assert stream.streams(d) == []

    @pytest.mark.parametrize("name", ["a/b", "a@b", "", ".hidden", "a b"])
    def test_a_name_that_cant_be_a_target_is_refused(self, d, name):
        with pytest.raises(ValueError):
            ShmStream(name, rate=1e6, freq=1e8, directory=d)

    def test_a_name_published_by_a_running_process_is_taken(self, d):
        Path(d).mkdir(parents=True)
        with (Path(d) / "t.ch1.json").open("w") as f:   # pid 1 is always running
            json.dump({"format": 2, "name": "t.ch1", "segment": "psdr-none", "gen": 4, "rate": 1, "freq": 1, "pid": 1}, f)
        with pytest.raises(FileExistsError):
            ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d)

    def test_a_name_left_by_a_dead_process_is_reused_at_the_next_generation(self, d):
        Path(d).mkdir(parents=True)
        dead = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
        with (Path(d) / "t.ch1.json").open("w") as f:
            json.dump({"format": 2, "name": "t.ch1", "segment": "psdr-none", "gen": 4, "rate": 1, "freq": 1,
                       "pid": int(dead.stdout)}, f)
        assert stream.streams(d) == [] and len(stream.streams(d, live=False)) == 1
        with ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d) as out:
            assert out.gen == 5 and out.writer.ring.stream_id == 5

    def test_a_manifest_of_another_format_is_not_read(self, d):
        Path(d).mkdir(parents=True)
        with (Path(d) / "x.json").open("w") as f:
            json.dump({"format": 1, "name": "x", "segment": "s", "pid": os.getpid()}, f)
        assert stream.streams(d) == []

    def test_samples_out_of_order_are_refused(self, d):
        with ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d) as out:
            out.publish(ramp(0, 10), 100)
            with pytest.raises(ValueError):
                out.publish(ramp(0, 10), 50)


class TestFinding:
    def test_find_lists_the_streams_published(self, d, monkeypatch):
        monkeypatch.setenv(stream.DIR_ENV, d)
        with ShmStream("t.ch1", rate=250e3, freq=433.92e6, label="ISM"), ShmStream("t.ch2", rate=1e6, freq=1e8):
            found = [i for i in pysdrlib.find() if i.driver == "shm"]
            assert [i.serial for i in found] == ["t.ch1", "t.ch2"]
            assert found[0].extra["info"] == {"label": "ISM"} and "433.92 MHz" in found[0].label
            sdr = found[0].open()
            try:
                assert sdr.name == "t.ch1" and sdr.get_rx_sample_rate() == 250e3
            finally:
                sdr.close()

    def test_a_target_string_opens_a_stream_by_the_end_of_its_name(self, d, monkeypatch):
        monkeypatch.setenv(stream.DIR_ENV, d)
        with ShmStream("rpps.ch3", rate=1e6, freq=1e8):
            sdr = pysdrlib.open("shm@ch3")
            try:
                assert sdr.name == "rpps.ch3"
            finally:
                sdr.close()

    def test_opening_what_isnt_there_says_what_is(self, d):
        with pytest.raises(err.NoDevice) as e:
            pysdrlib.open("shm", directory=d)
        assert e.value.reason == "none_attached"
        with ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d), ShmStream("t.ch2", rate=1e6, freq=1e8, directory=d):
            with pytest.raises(err.NoDevice, match="t.ch1, t.ch2"):
                pysdrlib.open("shm", directory=d)
            with pytest.raises(err.NoDevice, match="t.ch1"):
                pysdrlib.open("shm", name="t.ch9", directory=d)


class TestReceiving:
    def test_the_rate_and_frequency_are_the_publishers(self, d):
        with ShmStream("t.ch1", rate=250e3, freq=433.92e6, directory=d):
            sdr = pysdrlib.open("shm", name="t.ch1", directory=d)
            try:
                with pytest.raises(err.InvalidValue):   # another frequency than the publisher's can't be had
                    sdr.initialize(freq=100e6)
                with pytest.warns(UserWarning):
                    sdr.initialize(rate=2e6)
                assert (sdr.get_rx_freq(), sdr.get_rx_sample_rate()) == (433.92e6, 250e3)
                sdr.strict = True
                with pytest.raises(err.InvalidValue):
                    sdr.set_rx_sample_rate(2e6)
                assert not sdr.caps.channels["tx"]
            finally:
                sdr.close()

    def test_samples_arrive_in_order_with_the_publishers_gaps(self, d):
        with ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d) as out:
            sdr = opened(d)
            try:
                out.publish(ramp(1000, 1000), 1000)
                out.publish(ramp(2500, 1000), 2500)      # 500 lost before
                x, m = read(sdr, 2000)
                assert m.index == 0 and m.gaps == ((1000, 500),)
                assert np.array_equal(x, np.concatenate([ramp(1000, 1000), ramp(2500, 1000)]))
                assert x.dtype == np.complex64
            finally:
                sdr.close()

    def test_receiving_starts_with_what_is_published_next(self, d):
        with ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d) as out:
            out.publish(ramp(0, 1000), 0)
            sdr = opened(d)
            try:
                time.sleep(0.05)
                out.publish(ramp(1000, 500), 1000)
                x, m = read(sdr, 500)
                assert x[0] == 1000 and m.index == 0
            finally:
                sdr.close()

    def test_the_time_is_the_publishers(self, d):
        with ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d) as out:
            sdr = opened(d)
            try:
                out.publish(ramp(0, 1000), 0, wall_time=1.7e9)
                out.publish(ramp(1000, 1000), 1000)
                x, m = read(sdr, 1000)
                x, m2 = read(sdr, 1000)
                assert m.hw_time == pytest.approx(1.7e9) and m.wall_time == pytest.approx(1.7e9)
                assert m2.hw_time == pytest.approx(1.7e9 + 1e-3)
            finally:
                sdr.close()

    def test_a_retune_is_followed_with_an_event(self, d):
        with ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d) as out:
            sdr = opened(d)
            try:
                out.publish(ramp(0, 1000), 0)
                out.retune(rate=2e6, freq=1.01e8, bw=1.5e6)
                out.publish(ramp(7, 1000), 7)
                x, m = read(sdr, 2000)
                assert np.array_equal(x, np.concatenate([ramp(0, 1000), ramp(7, 1000)]))
                assert m.gaps == () and m.next_index == 2000
                kinds = {e.kind: (e.offset, e.value) for e in m.events}
                assert kinds["rate"] == (1000, 2e6) and kinds["freq"] == (1000, 1.01e8)
                assert sdr.get_rx_sample_rate() == 2e6 and sdr.manifest["gen"] == 1
                assert sdr.manifest["info"] == {"bw": 1.5e6}
            finally:
                sdr.close()

    def test_a_reader_behind_a_retune_still_finds_its_generations_time(self, d):
        with ShmStream("t.ch1", rate=1e5, freq=1e6, directory=d) as out:
            sdr = pysdrlib.open("shm", name="t.ch1", directory=d)
            try:
                gen0 = dict(sdr.manifest)                 # what a reader on generation 0 holds (no anchor yet)
                out.publish(ramp(0, 1000), 0, wall_time=1.7e9)
                out.retune(freq=2e6)                        # the manifest now describes generation 1
                assert stream.read_manifest(out.path)["anchors"] == {gen0["segment"]: [1.7e9, 0]}
                sdr._stamp(gen0, 100)
                assert (gen0["wall_time"], gen0["wall_index"]) == (1.7e9, 0)
            finally:
                sdr.close()

    def test_a_retune_at_a_block_boundary_is_an_event_at_offset_0(self, d):
        with ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d) as out:
            sdr = opened(d)
            try:
                out.publish(ramp(0, 1000), 0)
                x, m = read(sdr, 1000)
                out.retune(freq=1.01e8)
                out.publish(ramp(0, 1000), 0)
                x, m = read(sdr, 1000)
                assert [(e.offset, e.kind, e.value) for e in m.events] == [(0, "freq", 1.01e8)] and m.freq == 1.01e8
                out.publish(ramp(1000, 1000), 1000)
                x, m = read(sdr, 1000)
                assert m.events == ()                    # reported once
            finally:
                sdr.close()

    def test_lost_carries_what_the_read_had(self, d):
        out = ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d)
        sdr = opened(d)
        try:
            out.publish(ramp(0, 1500), 0)
            out.close()
            x, m = read(sdr, 1000)
            with pytest.raises(err.Lost) as e:
                sdr.read(1000, timeout=5, meta=True)
            assert np.array_equal(e.value.samples, ramp(1000, 500)) and e.value.samples.dtype == np.complex64
            assert (e.value.meta.index, e.value.meta.count) == (1000, 500)
            with pytest.raises(err.Lost) as e:
                sdr.read(1000, timeout=5)
            assert len(e.value.samples) == 0 and e.value.meta is None
        finally:
            sdr.close()

    def test_a_closed_stream_is_lost_once_read(self, d):
        out = ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d)
        sdr = opened(d)
        try:
            out.publish(ramp(0, 1000), 0)
            out.close()
            x, _ = read(sdr, 1000)
            assert x[-1] == 999
            with pytest.raises(err.Lost, match="closed"):
                sdr.read(1000, timeout=5)
        finally:
            sdr.close()


PUBLISHER = """
import sys, time, numpy as np
from pysdrlib.shm import ShmStream
s = ShmStream("t.ch1", rate=1e6, freq=1e8, directory=sys.argv[1])
s.publish(np.arange(1000).astype(np.complex64), 0)
print("ready", flush=True)
sys.stdin.readline()
s.publish(np.arange(1000, 2000).astype(np.complex64), 1000)
print("sent", flush=True)
sys.stdin.readline()
"""


class TestAnotherProcess:
    def test_a_stream_from_another_process_and_its_end(self, d):
        p = subprocess.Popen([sys.executable, "-I", "-c", PUBLISHER, d], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             text=True, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
        try:
            assert p.stdout.readline().strip() == "ready"
            sdr = opened(d)
            try:
                p.stdin.write("\n"), p.stdin.flush()
                assert p.stdout.readline().strip() == "sent"
                x, _ = read(sdr, 1000)
                assert x[0] == 1000
                p.kill()   # gone without closing: the stream is lost, not stalled
                p.wait()
                with pytest.raises(err.Lost, match="gone|closed"):
                    sdr.read(1000, timeout=10)
            finally:
                sdr.close()
        finally:
            if p.poll() is None:
                p.kill()
            p.wait()


def after_one_empty_read(monkeypatch, attr, then):
    """Run `then` once, just after the next ShmReader.<attr> that found nothing: between a reader's two looks"""
    state = {"armed": False}
    real = getattr(ring.ShmReader, attr)
    if attr == "read":
        def read(self, out, pos):
            got = real(self, out, pos)
            if state["armed"] and not got[0]:
                state["armed"] = False
                then()
            return got
        monkeypatch.setattr(ring.ShmReader, attr, read)
    else:
        def head(self):
            value = real.fget(self)
            if state["armed"]:
                state["armed"] = False
                then()
            return value
        monkeypatch.setattr(ring.ShmReader, attr, property(head))
    return state


class TestFollowing:
    def test_a_rate_increase_gets_a_queue_for_it(self, d):
        with ShmStream("t.ch1", rate=1e4, freq=1e8, directory=d, capacity=1 << 21) as out:
            sdr = opened(d)
            try:
                out.publish(ramp(0, 1000), 0)
                read(sdr, 1000)
                out.retune(rate=1e7)
                for k in range(10):
                    out.publish(ramp(k * 100_000, 100_000), k * 100_000)
                    time.sleep(0.02)
                x, m = read(sdr, 1_000_000)
                assert m.gaps == () and m.index == 1000 and np.array_equal(x, ramp(0, 1_000_000))
                assert sdr.stats.dropped == 0 and m.rate == 1e7
            finally:
                sdr.close()

    def test_what_is_queued_survives_the_queue_growing(self, d):
        with ShmStream("t.ch1", rate=1e4, freq=1e8, directory=d, capacity=1 << 21) as out:
            sdr = opened(d)
            try:
                out.publish(ramp(0, 1000), 0)
                time.sleep(0.05)                       # queued, not read
                out.retune(rate=1e7)
                out.publish(ramp(1000, 100_000), 0)
                time.sleep(0.1)                        # read late, but within what the reader is given
                x, m = read(sdr, 101_000)
                assert m.gaps == () and m.discarded == 0 and np.array_equal(x, ramp(0, 101_000))
            finally:
                sdr.close()

    def test_the_tail_before_a_retune_is_not_lost(self, d, monkeypatch):
        with ShmStream("t.ch1", rate=1e5, freq=1e6, directory=d) as out:
            def then():
                out.publish(ramp(0, 1000), 0)
                out.retune(freq=2e6)
                out.publish(ramp(1000, 1000), 0)
            state = after_one_empty_read(monkeypatch, "read", then)
            sdr = opened(d)
            try:
                time.sleep(0.02)
                state["armed"] = True
                x, m = read(sdr, 2000)
                assert np.array_equal(x, ramp(0, 2000)) and m.gaps == ()
            finally:
                sdr.close()

    def test_the_tail_before_a_close_is_not_lost_to_the_air(self, d, monkeypatch):
        air = Air("tail", directory=d)
        tx, rx = air.tx_channel(1000, 0, "samples"), air.rx_channel()
        tx.write(np.ones(100, np.complex64))
        assert rx.receive(0, 100, 0, 1000, "samples").real.sum() == 100
        def then():
            tx.write(np.ones(100, np.complex64))
            tx.close()
        after_one_empty_read(monkeypatch, "head", then)["armed"] = True
        rx.receive(100, 100, 0, 1000, "samples")                # the interleaving
        assert rx.receive(100, 100, 0, 1000, "samples").real.sum() == 100
        rx.close()

    def test_a_retune_before_start_rx_leaves_the_backlog(self, d):
        with ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d) as out:
            sdr = pysdrlib.open("shm", name="t.ch1", directory=d)
            try:
                sdr.initialize()
                out.retune(rate=2e6, freq=2e8)
                out.publish(np.full(5000, 7, np.complex64), 0)
                sdr.start_rx()
                assert sdr.get_rx_freq() == 2e8 and sdr.get_rx_sample_rate() == 2e6
                out.publish(ramp(0, 500), 5000)
                x, m = read(sdr, 500)
                assert np.array_equal(x, ramp(0, 500)) and (m.index, m.freq, m.rate, m.events) == (0, 2e8, 2e6, ())
            finally:
                sdr.close()


class TestOneOfAName:
    def test_a_second_publisher_in_this_process_is_refused(self, d):
        with ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d) as out:
            with pytest.raises(FileExistsError, match="this process"):
                ShmStream("t.ch1", rate=2e6, freq=2e8, directory=d)
            assert stream.read_manifest(out.path)["segment"] == out.writer.name
        with ShmStream("t.ch1", rate=2e6, freq=2e8, directory=d):   # closed: the name is free
            pass

    def test_one_that_was_dropped_frees_the_name(self, d):
        ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d)
        gc.collect()
        with ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d):
            pass


FORKS = """
import gc, os, sys, numpy as np
from pysdrlib.shm import ShmStream, ring, settings
out = ShmStream("t.ch1", rate=1e6, freq=1e8, directory=sys.argv[1])
bare = ring.ShmWriter(settings.ring.MIN_CAPACITY)
pid = os.fork()
if pid == 0:
    try:
        out.publish(np.zeros(0, np.complex64), 0)
        try:
            out.retune(freq=2e8)
        except ValueError:
            pass
        else:
            os._exit(2)
        out.close()
        bare.close_stream()
        bare.destroy()
        del out, bare
        gc.collect()
    except BaseException:
        os._exit(1)
    os._exit(0)
status = os.waitpid(pid, 0)[1]
assert status == 0, status
assert out.path.exists() and not out.writer.ring.closed and not bare.ring.closed
for w in (out.writer, bare):
    ring.ShmReader(w.name).close()       # the segment is still there
out.publish(np.zeros(10, np.complex64), 0, wall_time=1.0)
out.close(); bare.destroy()
assert not out.path.exists()
print("ok")
"""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_a_forked_child_leaves_the_parents_stream_alone(d):
    p = subprocess.run([sys.executable, "-I", "-c", FORKS, d], capture_output=True, text=True, timeout=30,
                       env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    assert p.returncode == 0 and p.stdout.strip() == "ok", p.stderr


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_the_manifest_keeps_the_publishers_pid(d, monkeypatch):
    with ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d) as out:
        pid = os.getpid()
        monkeypatch.setattr(os, "getpid", lambda: pid + 1)     # as in a forked child that publishes
        out.publish(ramp(0, 10), 0)
        monkeypatch.undo()
        assert stream.read_manifest(out.path)["pid"] == pid


class FakeKernel32:
    """The calls `_alive` makes on Windows: processes {pid: exit code} (259: still running); `denied` pids can't be opened"""
    def __init__(self, processes, denied=()):
        self.processes, self.denied, self.error, self.closed = processes, set(denied), 0, 0
    def OpenProcess(self, access, inherit, pid):
        if pid in self.denied:
            self.error = 5            # ERROR_ACCESS_DENIED
        elif pid not in self.processes:
            self.error = 87           # ERROR_INVALID_PARAMETER: no such process
        else:
            return pid
        return None
    def GetExitCodeProcess(self, handle, code):
        code._obj.value = self.processes[handle]
        return 1
    def CloseHandle(self, handle):
        self.closed += 1
        return 1


class TestWindows:
    """Simulated: these check the logic, not the real calls (nothing here runs on Windows)"""
    def test_whether_a_publisher_runs(self, monkeypatch):
        fake = FakeKernel32({10: 259, 11: 0, 12: 1}, denied=[13])
        monkeypatch.setattr(stream, "_WINDOWS", True)
        monkeypatch.setattr(stream, "_kernel32", lambda: (fake, lambda: fake.error))
        assert [stream.alive(p) for p in (10, 11, 12, 13, 14, 0, None)] == [True, False, False, True, False, False, False]
        assert fake.closed == 3

    def test_a_dead_publishers_name_is_free(self, d, monkeypatch):
        Path(d).mkdir(parents=True)
        with (Path(d) / "t.ch1.json").open("w") as f:
            json.dump({"format": 2, "name": "t.ch1", "segment": "psdr-none", "gen": 4, "rate": 1, "freq": 1, "pid": 999}, f)
        fake = FakeKernel32({})
        monkeypatch.setattr(stream, "_WINDOWS", True)
        monkeypatch.setattr(stream, "_kernel32", lambda: (fake, lambda: fake.error))
        assert stream.streams(d) == []
        with ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d) as out:
            assert out.gen == 5

    def test_a_manifest_busy_being_replaced_is_waited_for(self, d, monkeypatch):
        with ShmStream("t.ch1", rate=1e6, freq=1e8, directory=d) as out:
            monkeypatch.setattr(base_io, "_WINDOWS", True)
            calls = {"replace": 0, "open": 0}
            real_replace, real_open = os.replace, builtins.open
            def replace(src, dst):
                calls["replace"] += 1
                if calls["replace"] < 3:
                    raise PermissionError(13, "Access is denied")
                real_replace(src, dst)
            def busy_open(path, *a, **k):
                if str(path) == str(out.path):
                    calls["open"] += 1
                    if calls["open"] < 3:
                        raise PermissionError(13, "Access is denied")
                return real_open(path, *a, **k)
            monkeypatch.setattr(os, "replace", replace)
            out.publish(ramp(0, 10), 0)                       # writes the anchor
            monkeypatch.setattr(builtins, "open", busy_open)
            assert stream.read_manifest(out.path)["segment"] == out.writer.name
            assert calls == {"replace": 3, "open": 3}
            monkeypatch.undo()


@pytest.mark.skipif(not hasattr(os, "posix_fallocate"), reason="no way to reserve a segment's memory here")
class TestARingsMemory:
    """A ring written into a full /dev/shm kills the writer (SIGBUS): its memory is taken when it is made"""
    def test_is_taken_when_it_is_made(self):
        w = ring.ShmWriter(1 << 18)
        try:
            assert os.stat(ring.SHM / w.name).st_blocks * 512 >= (1 << 18) * 8
        finally:
            w.destroy()

    def test_with_no_room_there_is_no_ring(self, monkeypatch, d):
        made = []

        def full(fd, offset, length):
            made.append(os.readlink(f"/proc/self/fd/{fd}"))
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(os, "posix_fallocate", full)
        with pytest.raises(OSError, match="No space"):
            ring.ShmWriter(1 << 18)
        with pytest.raises(OSError, match="No space"):
            ShmStream("t.full", 1e6, 1e8, directory=d)
        assert len(made) == 2 and not any(os.path.exists(path) for path in made)   # (nothing left behind)
