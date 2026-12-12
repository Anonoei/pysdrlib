"""The air in a process of its own (`pysdrlib air`): a wall-clock receiver has it mix, and hears what it would have mixed itself"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from multiprocessing.connection import Listener

import numpy as np
import pytest

import pysdrlib
from pysdrlib.air import Air, process
from pysdrlib.shm import stream
from pysdrlib.sim import Sim

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the air process's socket is a Unix one here")


# `pysdrlib air`, which also ends when its stdin does: a test run that is killed gets no teardown to stop it in
TIED = ("import os, sys, threading\n"
        "threading.Thread(target=lambda: (os.read(0, 1), os._exit(1)), daemon=True).start()\n"
        "from pysdrlib.cli import main\n"
        "main(sys.argv[1:])\n")


@pytest.fixture
def running(tmp_path):
    air = Air("proc", directory=str(tmp_path), latency=0.01, poll=0.002, lead=0.01)
    proc = subprocess.Popen([sys.executable, "-c", TIED, "air", "proc", "--directory", str(tmp_path),
                             "--latency", "0.01", "--poll", "0.002", "--lead", "0.01"],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    end = time.time() + 15
    while process.running(air) is None and time.time() < end:
        time.sleep(0.05)
    assert process.running(air) is not None, "the air process did not start"
    air.proc = proc
    yield air
    proc.terminate()
    try:
        proc.wait(10)
    finally:
        proc.kill()   # (one that didn't stop fails the test, and is not left running)
        proc.stdin.close()


def radios(air, block=2000, rate=1e6):
    tx = Sim(air=air, transmit=True, block_samples=block)
    rx = Sim(air=air, block_samples=block)
    tx.open(); rx.open()
    rx.initialize(freq=100e6, rate=rate)
    tx.set_tx_freq(100e6); tx.set_tx_sample_rate(rate)
    tx.start_tx(); rx.start_rx()
    return tx, rx


def hear(tx, rx, level=0.5, blocks=60, block=2000):
    """What a receiver reads while a transmitter keeps sending: all of it"""
    got = []
    for _ in range(blocks):
        tx.write(np.full(block, level, np.complex64))
        got.append(rx.read(block, timeout=3))
    return np.concatenate(got)


def until(tx, rx, done, seconds=15.0, level=0.5):
    """Hear until `done(the last 16000 samples)`: a loaded machine takes longer for a change to come through, and a
    receiver behind has samples from before it queued"""
    end = time.monotonic() + seconds
    while True:
        y = hear(tx, rx, level, blocks=10)[-16000:]
        if done(y):
            return y
        assert time.monotonic() < end, "not heard in time"


def test_a_receiver_uses_the_process_when_there_is_one(running):
    tx, rx = radios(running)
    assert isinstance(rx._air_rx, process.RemoteRx)
    tx.close(); rx.close()


def test_a_receiver_mixes_for_itself_without_one(tmp_path):
    air = Air("none", directory=str(tmp_path))
    rx = Sim(air=air)
    rx.open()
    assert not isinstance(rx._air_rx, process.RemoteRx)
    rx.close()
    with pytest.raises(pysdrlib.err.NoDevice, match="no process"):
        Sim(air=Air("none", directory=str(tmp_path), process=True)).open()


def test_what_a_transmitter_sends_is_heard_through_the_process(running):
    tx, rx = radios(running)
    y = hear(tx, rx)
    assert abs(np.abs(y[-4000:]).mean() - 0.5) < 0.02
    tx.close(); rx.close()


def test_the_link_settings_are_the_receivers_own(running):
    running.delay = 5e-3   # 5 ms: the receiver says so, the process does it
    tx, rx = radios(running)
    y = hear(tx, rx, blocks=80)
    on = np.flatnonzero(np.abs(y) > 0.25)
    assert len(on) and abs(np.abs(y[-4000:]).mean() - 0.5) < 0.02
    tx.close(); rx.close()


def test_a_retune_goes_to_the_process(running):
    tx, rx = radios(running)
    hear(tx, rx, blocks=10)
    rx.set_rx_freq(100.01e6)   # the transmitter is now 10 kHz below the receiver

    def tone(y):
        return np.fft.fftfreq(len(y), 1e-6)[np.argmax(np.abs(np.fft.fft(y * np.hanning(len(y)))))]

    until(tx, rx, lambda y: abs(tone(y) + 10e3) < 600)
    tx.close(); rx.close()


def test_several_receivers_are_each_mixed_for(running):
    tx = Sim(air=running, transmit=True, block_samples=2000)
    tx.open(); tx.set_tx_freq(100e6); tx.set_tx_sample_rate(1e6); tx.start_tx()
    rxs = []
    for i in range(3):
        rx = Sim(air=running, block_samples=2000, position=(300_000.0 * i, 0, 0))   # each a ms of light further
        rx.open(); rx.initialize(freq=100e6, rate=1e6); rx.start_rx(); rxs.append(rx)
    got = [[] for _ in rxs]
    for _ in range(80):
        tx.write(np.full(2000, 0.5, np.complex64))
        for i, rx in enumerate(rxs):
            got[i].append(rx.read(2000, timeout=3))
    for g in got:
        y = np.concatenate(g)
        assert abs(np.abs(y[-4000:]).mean() - 0.5) < 0.02
    tx.close()
    for rx in rxs:
        rx.close()


def test_a_signal_while_the_sessions_are_looked_at_still_stops_it(tmp_path):
    """SIGTERM arrives on the main thread, which may hold the lock stopping takes: the process ends all the same"""
    code = ("import signal, sys\n"
            "from pysdrlib.air import process\n"
            "def now(self):\n"
            "    with self._lock:\n"
            "        signal.raise_signal(signal.SIGTERM)\n"
            "        return []\n"
            "process.AirProcess.sessions_now = now\n"
            "process.serve('sig', sys.argv[1])\n")
    subprocess.run([sys.executable, "-c", code, str(tmp_path)], check=True, timeout=15)


# --- what is believed of a process --- #
def plant(directory, name, address, key=b"k" * 16):
    (directory / f"air-{name}.key").write_bytes(key)
    (directory / f"air-{name}.proc").write_text(json.dumps({"pid": os.getpid(), "address": address, "family": "AF_UNIX"}))


def test_a_process_named_in_a_directory_others_can_write_is_not_believed(tmp_path):
    air = Air("planted", directory=str(tmp_path))
    plant(tmp_path, "planted", str(tmp_path / "no.sock"))
    tmp_path.chmod(0o700)
    assert process.running(air) is not None
    tmp_path.chmod(0o777)
    assert process.running(air) is None
    rx = Sim(air=air)
    rx.open()
    assert not isinstance(rx._air_rx, process.RemoteRx)
    rx.close()


def test_a_directory_behind_another_users_link_is_not_believed(tmp_path, monkeypatch):
    (tmp_path / "real").mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "real")
    assert stream.trusted(link)   # (our own)
    lstat = os.lstat

    def anothers(path, **kw):
        st = lstat(path, **kw)
        if str(path) == str(link):
            fields = list(st[:10])
            fields[4] = os.getuid() + 1   # st_uid
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(os, "lstat", anothers)
    assert not stream.trusted(link)
    with pytest.raises(PermissionError):
        stream.secure(link)


class Evil:
    """What unpickling would run"""
    def __init__(self, marker):
        self.marker = marker

    def __reduce__(self):
        return (os.mkdir, (self.marker,))


def test_what_a_process_answers_is_never_unpickled(tmp_path):
    # (a short path: a Unix socket's is limited)
    with tempfile.TemporaryDirectory() as short:
        address, marker = os.path.join(short, "e.sock"), str(tmp_path / "ran")
        tmp_path.chmod(0o700)
        plant(tmp_path, "evil", address)
        listener = Listener(address, "AF_UNIX", authkey=b"k" * 16)

        def answer():
            conn = listener.accept()
            conn.recv_bytes()
            conn.send(Evil(marker))
            conn.close()

        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        rx = Air("evil", directory=str(tmp_path)).rx_channel()
        rx.anchor(time.time(), 0)
        with pytest.warns(pysdrlib.warn._Warning, match="gone"):
            rx.receive(0, 1000, 100e6, 1e6, "wall")
        thread.join(5)
        assert not os.path.exists(marker)
        rx.close()
        listener.close()


# --- a stream again, other threads, and the process going --- #
def level(y):
    return np.abs(y[-4000:]).mean()


def test_a_receiver_hears_again_after_stop_and_start(running):
    tx, rx = radios(running)
    assert abs(level(hear(tx, rx)) - 0.5) < 0.02
    rx.stop_rx()
    rx.start_rx()
    assert abs(level(hear(tx, rx)) - 0.5) < 0.02
    tx.close(); rx.close()


def test_settings_from_another_thread_while_it_receives(running):
    tx, rx = radios(running)
    hear(tx, rx, blocks=5)
    stop, failed = threading.Event(), []

    def move():
        try:
            while not stop.is_set():
                rx.set_position((0.0, 0.0, 0.0))
                rx.set_reference(0.0)
        except Exception as e:
            failed.append(e)

    movers = [threading.Thread(target=move) for _ in range(3)]
    for t in movers:
        t.start()
    try:
        y = hear(tx, rx, blocks=100)
    finally:
        stop.set()
        for t in movers:
            t.join(10)
    assert not failed and not rx._air_rx._gone
    assert abs(level(y) - 0.5) < 0.02
    tx.close(); rx.close()


def test_a_stream_ignored_before_the_first_block(running):
    tx = Sim(air=running, transmit=True, block_samples=2000)
    tx.open(); tx.set_tx_freq(100e6); tx.set_tx_sample_rate(1e6); tx.start_tx()
    tx.write(np.full(2000, 0.5, np.complex64))
    rx = Sim(air=running, block_samples=2000)
    rx.open(); rx.initialize(freq=100e6, rate=1e6)
    rx._air_rx.ignore(tx._air_tx[0].stream.name)
    rx.start_rx()
    y = hear(tx, rx, blocks=40)
    assert not rx._air_rx._gone and np.abs(y).max() < 0.01
    tx.close(); rx.close()


@pytest.mark.parametrize("how", ["terminate", "kill"])
def test_a_receiver_mixes_for_itself_once_the_process_goes(running, how):
    tx, rx = radios(running)
    hear(tx, rx, blocks=10)
    with pytest.warns(pysdrlib.warn._Warning, match="gone"):   # (the sim goes on receiving meanwhile)
        getattr(running.proc, how)()
        running.proc.wait(10)
        until(tx, rx, lambda y: rx._air_rx._gone and abs(level(y) - 0.5) < 0.02)
    rx.set_rx_freq(100.01e6)   # a retune, which would have gone to the process
    rx.set_position((0.0, 0.0, 0.0))
    until(tx, rx, lambda y: abs(level(y) - 0.5) < 0.02)
    tx.close(); rx.close()
