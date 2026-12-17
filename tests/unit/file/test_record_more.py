"""record of several channels, of a stream that ends, and FileSink.missing"""
import socket
import threading
import time

import numpy as np
import pytest

import pysdrlib
from pysdrlib import File, FileSink
from pysdrlib.file import sigmf


def test_a_file_per_channel(tmp_path):
    with pysdrlib.open("sim", channels=2) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        done = pysdrlib.record(sdr, tmp_path / "cap.sigmf", channel=(0, 1), samples=5000, gain=0.5)
        assert not sdr.state["rx"]
    assert done.samples == 5000 and done.bytes == 2 * 5000 * 8 and done.lost == 0
    assert [p.channel for p in done.channels] == [0, 1]
    assert [p.path.name for p in done.channels] == ["cap-ch0.sigmf-data", "cap-ch1.sigmf-data"]
    a, b = (File(p.path).read(10_000) for p in done.channels)
    assert len(a) == len(b) == 5000 and not np.array_equal(a, b)


def test_a_channel_twice_is_refused(tmp_path):
    with pysdrlib.open("sim", channels=2) as sdr, pytest.raises(ValueError):
        pysdrlib.record(sdr, tmp_path / "a.cf32", channel=(0, 0), samples=1)


def test_missing(tmp_path):
    with FileSink(tmp_path / "a.sigmf", rate=1e6) as out:
        out.write(np.zeros(10, np.complex64))
        out.missing(7)
        out.write(np.zeros(10, np.complex64))
        assert out.lost == 7 and out.count == 20
    [note] = sigmf.read(tmp_path / "a.sigmf").annotations
    assert note["core:sample_start"] == 10 and "7 samples missing" in note["core:comment"]


def test_the_command_records_channels(tmp_path, capsys):
    from pysdrlib.cli import main
    with pytest.raises(SystemExit) as done:
        main(["record", "sim", "--init", "channels=2", "-c", "0,1", "--freq", "100e6", "--rate", "1e6",
              "--gain", "auto", "-n", "4096", "-o", str(tmp_path / "c.sigmf")])
    assert not done.value.code
    assert all(sigmf.read(tmp_path / f"c-ch{ch}.sigmf").freq == 100e6 for ch in (0, 1))
    assert "auto gain channel 1" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="no channel 1"):
        main(["record", "sim", "-c", "1", "-n", "1", "-o", str(tmp_path / "d.cf32")])


def test_tx_gain_is_read_as_rx_gain_is():
    pytest.importorskip("zmq")
    from pysdrlib import units
    from pysdrlib.remote.cli import build_parser
    parse = lambda g: build_parser().parse_args(["client", "ipc:///x", "tx", "sim", "-i", "f", f"--tx-gain={g}"]).tx_gain
    assert parse("0.5") == 0.5 and parse("-6dB") == units.dB(-6)
    for bad in ("auto", "30"):
        with pytest.raises(SystemExit):
            parse(bad)


def sent_by_a_server(samples):
    """A TCP server that sends `samples` to whoever connects, a moment later, then closes. -> its port"""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()

    def send():
        with server, server.accept()[0] as client:
            time.sleep(0.3)
            client.sendall(samples.tobytes())
    threading.Thread(target=send, daemon=True).start()
    return server.getsockname()[1]


def test_the_end_of_a_recording_played_is_recorded(tmp_path):
    x = (np.arange(100_000) / 200_000).astype(np.complex64)
    x.tofile(tmp_path / "in.cf32")
    with pysdrlib.open("file", path=tmp_path / "in.cf32", rate=1e6) as sdr:
        with pytest.raises(pysdrlib.err.Timeout):
            pysdrlib.record(sdr, tmp_path / "out.cf32", seconds=10, timeout=0.5)
    np.testing.assert_array_equal(np.fromfile(tmp_path / "out.cf32", np.complex64), x)


def test_the_end_of_a_stream_that_closed_is_recorded(tmp_path):
    port = sent_by_a_server(np.ones(100_000, np.complex64))
    with pysdrlib.open("tcpiq", host="127.0.0.1", port=port) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        with pytest.raises(pysdrlib.err.Lost):
            pysdrlib.record(sdr, tmp_path / "out.cf32", seconds=10, timeout=2)
    assert len(np.fromfile(tmp_path / "out.cf32", np.complex64)) == 100_000


def test_seconds_hold_at_a_low_rate(tmp_path):
    np.zeros(100_000, np.complex64).tofile(tmp_path / "in.cf32")
    with pysdrlib.open("file", path=tmp_path / "in.cf32", rate=8000) as sdr:
        done = pysdrlib.record(sdr, tmp_path / "out.cf32", seconds=0.5)
    # (a replay is paced by the clock: what it made is what the time allows, however long a loaded computer took over it)
    assert 0.5 <= done.elapsed and 3000 <= done.samples <= 8000 * done.elapsed + 1600


def test_a_stream_that_never_starts_says_what_was_asked(tmp_path):
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(rate=1e6)
        sdr.start_rx()
        sdr.stall()
        time.sleep(0.4)   # (the block being delivered)
        sdr.flush()
        with pytest.raises((pysdrlib.err.Timeout, pysdrlib.err.StreamStalled)):
            pysdrlib.record(sdr, tmp_path / "out.cf32", samples=1000, timeout=0.2)


def test_a_file_that_will_not_close_leaves_the_others_closed_and_the_radio_stopped(tmp_path, monkeypatch):
    close, closed = FileSink.close, []

    def failing(sink):
        close(sink)
        closed.append(sink.path.name)
        if "ch0" in sink.path.name:
            raise OSError(28, "No space left on device")
    monkeypatch.setattr(FileSink, "close", failing)
    with pysdrlib.open("sim", channels=2) as sdr:
        sdr.initialize(rate=1e6)
        with pytest.raises(OSError, match="No space"):
            pysdrlib.record(sdr, tmp_path / "a.cf32", channel=(0, 1), samples=100)
        assert not sdr.state["rx"]
    assert closed == ["a-ch0.cf32", "a-ch1.cf32"]


def test_metadata_is_written_when_the_last_samples_do_not_reach_the_disk(tmp_path):
    out = FileSink(tmp_path / "a.sigmf", rate=1e6, open=True)
    out.write(np.zeros(10, np.complex64))
    out.annotate("here")
    real = out.f

    class Full:
        def close(self):
            real.close()
            raise OSError(28, "No space left on device")
    out.f = Full()
    with pytest.raises(OSError):
        out.close()
    assert not out.is_open and sigmf.read(tmp_path / "a.sigmf").annotations[0]["core:comment"] == "here"


def test_the_lowest_rate_loses_nothing(tmp_path):
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(rate=1000)
        done = pysdrlib.record(sdr, tmp_path / "out.cf32", seconds=1)
    assert done.lost == 0 and 800 <= done.samples <= 1500


def test_channels_can_be_named(tmp_path):
    with pysdrlib.open("sim", channels=2) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        done = pysdrlib.record(sdr, tmp_path / "cap.sigmf", channel=(0, 1), samples=2000, names=("H", "V"))
        assert [p.path.name for p in done.channels] == ["cap-H.sigmf-data", "cap-V.sigmf-data"]
        for bad in (("H",), ("H", "H"), "HV", ("a/b", "c")):
            with pytest.raises(ValueError):
                pysdrlib.record(sdr, tmp_path / "x.sigmf", channel=(0, 1), samples=10, names=bad)
        with pytest.raises(ValueError):
            pysdrlib.record(sdr, tmp_path / "y.sigmf", channel=0, samples=10, names=("H",))


def test_a_recording_ends_when_the_stop_event_is_set(tmp_path):
    import threading

    import pysdrlib
    stop = threading.Event()
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        n = []
        def progress(r):
            n.append(1)
            if len(n) == 3:
                stop.set()
        rec = pysdrlib.record(sdr, tmp_path / "x.sigmf", progress=progress, stop=stop)
        assert 3 <= len(n) <= 5 and rec.samples > 0
        stop.clear()
        stop.set()
        rec = pysdrlib.record(sdr, tmp_path / "y.sigmf", stop=stop)     # a stop alone is a limit, ending at the first block
        assert rec.samples > 0
