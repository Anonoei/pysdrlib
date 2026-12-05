"""record of several channels, and FileSink.missing"""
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
              "--rx-gain", "auto", "-n", "4096", "-o", str(tmp_path / "c.sigmf")])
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
