"""Device.stream's stop and cut, and its end with a recording"""
import threading

import numpy as np
import pytest

import pysdrlib
from pysdrlib import FileSink
from pysdrlib.base.stream import Event, RxMeta, _piece


def test_stop_ends_the_loop():
    stop, got = threading.Event(), []
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(rate=1e6)
        with sdr.stream(1000, stop=stop) as s:
            for x in s:
                got.append(len(x))
                if len(got) == 3:
                    stop.set()
    assert got == [1000] * 3


def test_stop_ends_a_wait_for_a_block():
    stop = threading.Event()
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(rate=1e5)
        threading.Timer(0.2, stop.set).start()
        with sdr.stream(10_000_000, stop=stop) as s:   # 100 s of samples
            assert list(s) == []


@pytest.mark.parametrize("realtime", [False, True])
def test_a_recording_ends_the_loop_with_what_is_left(tmp_path, realtime):
    x = (np.arange(25_000) / 25_000).astype(np.complex64)
    with FileSink(tmp_path / "a.cf32", rate=1e6) as out:
        out.write(x)
    with pysdrlib.open("file", path=str(tmp_path / "a.cf32"), rate=1e6, realtime=realtime) as sdr:
        sdr.initialize()
        with sdr.stream(10_000, meta=True) as s:
            got = list(s)
    assert [len(b) for b, _ in got] == [10_000, 10_000, 5_000]
    assert [m.count for _, m in got] == [10_000, 10_000, 5_000]
    np.testing.assert_array_equal(np.concatenate([b for b, _ in got]), x)


def test_cut_splits_at_a_retune():
    # (paced: a sim that runs ahead as fast as it can has queued more samples at the old frequency than the stream asks
    # for, on a fast machine, and nothing of the new one reaches it)
    with pysdrlib.open("sim", realtime=True, block_samples=1000) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        sdr.start_rx()
        sdr.read(1500)
        sdr.set_rx_freq(101e6)
        got = []
        with sdr.stream(20_000, meta=True, flush=False, cut=True) as s:
            for x, m in s:
                got.append((len(x), m))
                if sum(n for n, _ in got) >= 20_000:
                    break
    assert len(got) == 2 and sum(n for n, _ in got) == 20_000
    first, second = got[0][1], got[1][1]
    assert (first.freq, second.freq) == (100e6, 101e6) and second.follows(first)
    assert first.count == got[0][0] and [e.kind for e in second.events if e.offset == 0] == ["freq"]


def test_stop_and_cut_over_a_server():
    pytest.importorskip("zmq")
    from pysdrlib.remote import Server
    stop = threading.Event()
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=30) as server:
        with pysdrlib.open(f"{server.endpoint}/sim") as sdr:
            sdr.initialize(rate=1e6)
            with sdr.stream(1000, stop=stop, cut=True) as s:
                for x in s:
                    stop.set()


def test_a_cut_piece_is_timed_at_each_rate_before_it():
    m = RxMeta(index=0, count=3000, freq=1e6, rate=1000.0, time=0.0, events=(Event(1000, "rate", 2000.0),))
    assert _piece(m, 2000, 3000).time == pytest.approx(1.0 + 0.5)
    gap = RxMeta(index=0, count=3000, freq=1e6, rate=1000.0, time=0.0, gaps=((1000, 200),),
                 events=(Event(1000, "rate", 2000.0),))
    assert _piece(gap, 2000, 3000).time == pytest.approx(1.0 + 0.6)
