"""The air in a process of its own (`pysdrlib air`): a wall-clock receiver has it mix, and hears what it would have mixed itself"""
import subprocess
import sys
import time

import numpy as np
import pytest

import pysdrlib
from pysdrlib.air import Air, process
from pysdrlib.sim import Sim

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the air process's socket is a Unix one here")


@pytest.fixture
def running(tmp_path):
    air = Air("proc", directory=str(tmp_path), latency=0.01, poll=0.002, lead=0.01)
    proc = subprocess.Popen([sys.executable, "-m", "pysdrlib.cli", "air", "proc", "--directory", str(tmp_path),
                             "--latency", "0.01", "--poll", "0.002", "--lead", "0.01"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    end = time.time() + 15
    while process.running(air) is None and time.time() < end:
        time.sleep(0.05)
    assert process.running(air) is not None, "the air process did not start"
    yield air
    proc.terminate()
    proc.wait(10)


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
    y = hear(tx, rx, blocks=40)[-16000:]
    f = np.fft.fftfreq(len(y), 1e-6)[np.argmax(np.abs(np.fft.fft(y * np.hanning(len(y)))))]
    assert abs(f + 10e3) < 600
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
