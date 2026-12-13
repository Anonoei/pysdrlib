"""`pysdrlib record`: a radio attached here to a file, on the simulated one"""
import argparse
import signal
import sys
import subprocess
import time
import numpy as np
import pytest

import pysdrlib
from pysdrlib import options, units
from pysdrlib import cli


def record(*args):
    with pytest.raises(SystemExit) as exit:
        cli.main(["record", *args])
    return exit.value.code


def test_records_sigmf_with_auto_gain(tmp_path, capsys):
    out = tmp_path / "a.sigmf"
    assert record("sim", "--freq", "433e6", "--rate", "1e6", "--gain", "auto", "--headroom", "6", "-f", "ci8",
                  "-n", "50000", "-o", str(out)) == 0
    text = capsys.readouterr().out
    assert "auto gain:" in text and "wrote 50,000 samples" in text
    f = pysdrlib.File(out, scale=True)
    assert f.max_samp == 50_000 and f.rate == 1e6 and f.freq == 433e6 and f.meta.raw["global"]["core:hw"].startswith("Sim")

    with pysdrlib.open("sim") as sdr:   # the gain recorded is find_gain's, less the headroom
        sdr.initialize(freq=433e6, rate=1e6)
        sdr.find_gain(headroom_db=6)
        assert f.meta.context.gains == sdr.get_rx_gains_db()


def test_records_raw_with_a_gain_and_a_setting(tmp_path, capsys):
    out = tmp_path / "a.cfile"
    assert record("sim", "--rate", "1e6", "--gain", "0.5", "--set", "rx_if_gain=5", "-n", "1000", "-o", str(out)) == 0
    assert "set_rx_if_gain(5) -> 5" in capsys.readouterr().out
    assert np.fromfile(out, dtype=np.complex64).size == 1000


@pytest.mark.parametrize("args, message", [
    (("sim", "-n", "10", "-f", "cx99"), "unknown format"),
    (("sim", "--size", "1"), "holds no"),
    (("sim", "-n", "10", "--headroom", "3"), "--headroom"),
    (("sim", "-n", "10", "--gain", "auto", "--headroom", "-3"), "--headroom"),
    (("sim", "-n", "10", "--gain", "auto", "--set", "rx_if_gain=3"), "overwrite"),
    (("-n", "10"), "no radio attached"),
    (("nosuch", "-n", "10"), "no driver"),
    (("sim", "--label", "no such radio", "-n", "10"), "no sim attached"),
])
def test_what_is_wrong_is_said_and_nothing_is_written(tmp_path, monkeypatch, args, message):
    from pysdrlib import devices
    if args[0].startswith("-"):   # no radio named, and none here, whatever is plugged in
        monkeypatch.setattr(devices, "find", lambda driver=None, **kwargs: [])
    out = tmp_path / "a.cfile"
    assert message in str(record(*args, "-o", str(out)))
    assert not out.exists()


def test_a_radio_chosen_by_label(tmp_path, monkeypatch):
    from pysdrlib import devices
    info = devices.DeviceInfo("sim", "Bench radio", serial="ab12")
    monkeypatch.setattr(devices, "find", lambda driver=None, **kwargs: [info])
    out = tmp_path / "a.cfile"
    assert record("--label", "bench", "--serial", "12", "-n", "100", "-o", str(out)) == 0
    assert out.stat().st_size == 800


def test_a_description(tmp_path, capsys):
    out = tmp_path / "d.sigmf"
    assert record("sim", "--rate", "1M", "-n", "100", "--description", "roof", "-o", str(out)) == 0
    assert pysdrlib.File(tmp_path / "d.sigmf-data").meta.description == "roof"
    assert record("sim", "--rate", "1M", "-n", "100", "--description", "roof", "-o", str(tmp_path / "r.cf32")) == 0
    assert pysdrlib.File(tmp_path / "r.cf32").meta.description == "roof"   # (beside it: r.cf32.sigmf-meta)
    assert "metadata" in record("sim", "--rate", "1M", "-n", "100", "--description", "roof", "--no-sigmf", "-o",
                                str(tmp_path / "d.cf32"))
    assert not (tmp_path / "d.cf32").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="sends signals")
@pytest.mark.parametrize("signum", ["SIGINT", "SIGTERM", "SIGHUP"])
def test_records_until_interrupted(tmp_path, signum):
    out = tmp_path / "a.sigmf"
    data = tmp_path / "a.sigmf-data"
    proc = subprocess.Popen([sys.executable, "-c", "from pysdrlib.cli import main; main()", "record", "sim",
                             "--rate", "1M", "-o", str(out)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))   # (a background shell leaves SIGINT ignored)
    try:
        deadline = time.monotonic() + 30
        while not (data.exists() and data.stat().st_size) and time.monotonic() < deadline:
            time.sleep(0.05)
        proc.send_signal(getattr(signal, signum))
        text, errors = proc.communicate(timeout=30)
    finally:
        proc.kill()
    assert proc.returncode == 0, errors
    assert "wrote" in text and pysdrlib.File(out).max_samp == data.stat().st_size // 8 > 0


@pytest.mark.skipif(sys.platform == "win32", reason="sends signals")
@pytest.mark.parametrize("signum", ["SIGINT", "SIGTERM", "SIGHUP"])
def test_a_signal_during_the_first_write_still_counts_it(tmp_path, capsys, monkeypatch, signum):
    """Arriving between a channel's write and the other's: both are written and counted, and reported"""
    if signal.getsignal(getattr(signal, signum)) is signal.SIG_IGN:
        pytest.skip(f"{signum} is ignored here (started in the background by a shell?): there is nothing to catch")
    write, sent = pysdrlib.FileSink.write, []

    def interrupted(self, *args, **kwargs):
        write(self, *args, **kwargs)
        if not sent:
            sent.append(True)
            signal.raise_signal(getattr(signal, signum))
    monkeypatch.setattr(pysdrlib.FileSink, "write", interrupted)
    assert record("sim", "--init", "channels=2", "--rate", "1M", "-c", "0,1", "-o", str(tmp_path / "a.cfile")) == 0
    assert "wrote 65,536 samples each" in capsys.readouterr().out
    assert [(tmp_path / f"a-ch{ch}.cfile").stat().st_size for ch in (0, 1)] == [65536 * 8] * 2
    assert getattr(signal.getsignal(getattr(signal, signum)), "__name__", "") != "hold"


def test_the_options_take_units():
    args = cli.build_parser().parse_args(["record", "sim", "--freq", "1200.36M", "--rate", "250k", "-n", "1M", "-t", "5min",
                                          "--size", "2MB", "--gain", "30dB", "-o", "x"])
    assert (args.freq, args.rate, args.samples, args.time) == (1_200_360_000, 250_000, 1_000_000, 300)
    assert args.size == 2_000_000 and args.gain == units.dB(30)
    from pysdrlib.options import parse_setting
    assert parse_setting("rx_freq=2.4G") == ("rx_freq", 2.4e9) and parse_setting("name=100m") == ("name", "100m")
    for bad in (["--freq", "100m"], ["-t", "5w"], ["-n", "1.5"], ["--gain", "high"]):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(["record", "sim", *bad, "-o", "x"])


@pytest.mark.parametrize("extra, samples", [([], 12_500), (["-n", "100"], 100), (["-n", "1M"], 12_500)])
def test_a_recording_stops_at_its_size(tmp_path, extra, samples):
    out = tmp_path / "a.cfile"
    assert record("sim", "--rate", "1M", "--size", "100.007kB", *extra, "-o", str(out)) == 0
    assert out.stat().st_size == samples * 8


def test_gain_in_decibels(tmp_path):
    out = tmp_path / "a.sigmf"
    assert record("sim", "--gain", "30dB", "-n", "100", "-o", str(out)) == 0
    assert sum(pysdrlib.File(out).meta.context.gains.values()) == 30


def test_status_lines_where_asked_for(tmp_path, capsys):
    out = str(tmp_path / "a.cfile")
    assert record("sim", "--rate", "1M", "-n", "20000", "-o", out) == 0
    assert capsys.readouterr().err == ""   # (not a terminal)
    assert record("sim", "--rate", "1M", "-n", "20000", "--status", "-o", out) == 0
    err = capsys.readouterr().err
    assert "20 kS" in err and "160 kB" in err and "100%" in err and "dBFS" in err and "\x1b" not in err


def test_a_status_line_is_redrawn_on_a_terminal_and_makes_way_for_warnings(monkeypatch):
    import io
    import warnings
    from pysdrlib.status import Status

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    # (on Windows only a real console is told to redraw: this one takes the codes)
    monkeypatch.setattr("pysdrlib.status.redraws", lambda stream: True)
    stream, seen = Terminal(), []
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        warnings.showwarning = lambda *a, **k: seen.append(stream.getvalue())
        with Status(lambda: "working", stream=stream) as status:
            status.draw()
            warnings.warn("lost samples")
            status.draw()
            status.draw()
    assert seen[0].endswith("\x1b[1F\x1b[J")             # cleared before the warning
    assert stream.getvalue().count("\x1b[1F") == 3       # that clear, then one line over another (and at the end)


def test_record_from_python(tmp_path):
    seen = []
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(freq=433e6, rate=1e6)
        done = pysdrlib.record(sdr, tmp_path / "a.sigmf", "ci8", samples=100_000, gain="auto", headroom_db=6,
                               extra={"myapp:site": "roof"}, description="a test",
                               progress=lambda r: seen.append((r.samples, r.fraction)))
        assert not sdr.state["rx"]
    assert done.samples == 100_000 and done.bytes == 200_000 and done.gain is not None and not done.lost
    assert seen == [(65536, 0.65536), (100_000, 1.0)]
    f = pysdrlib.File(done.path)
    assert f.meta.description == "a test" and f.meta.raw["global"]["myapp:site"] == "roof" and f.rate == 1e6 and f.freq == 433e6 and f.meta.context.gains


def test_progress_can_stop_it_and_a_stream_already_running_keeps_running(tmp_path):
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(rate=1e6)
        sdr.start_rx()
        done = pysdrlib.record(sdr, tmp_path / "a.cfile", progress=lambda r: True)
        assert sdr.state["rx"] and done.samples == 65536 and done.fraction is None


@pytest.mark.parametrize("kwargs", [{}, {"samples": 1, "headroom_db": 3},
                                    {"size": 1}, {"samples": 1, "extra": {"myapp:a": 1}, "sigmf": False}])
def test_record_refuses_before_touching_anything(tmp_path, kwargs):
    path = tmp_path / "a.cfile"
    path.write_bytes(b"kept")
    with pysdrlib.open("sim") as sdr, pytest.raises(ValueError):
        pysdrlib.record(sdr, path, **kwargs)
    assert path.read_bytes() == b"kept"


@pytest.mark.parametrize("name", ["played.cfile", "played.sigmf"])
def test_a_replay_is_never_recorded_onto_itself(tmp_path, name):
    path = tmp_path / name
    with pysdrlib.FileSink(path, "cf32", rate=1e6) as out:
        out.write(np.zeros(1000, np.complex64))
    with pysdrlib.open("file", path=str(path), rate=1e6) as sdr, pytest.raises(ValueError, match="erase"):
        pysdrlib.record(sdr, path, samples=10)
    assert pysdrlib.File(path, "cf32").max_samp == 1000


def test_auto_gain_gives_up_when_samples_stop(tmp_path):
    path = tmp_path / "short.cfile"
    np.zeros(1000, np.complex64).tofile(path)
    assert "error" in str(record("file", "--arg", f"path={path}", "--arg", "rate=1e6", "--gain", "auto", "--timeout",
                                 "500ms", "-n", "10", "-o", str(tmp_path / "o.cfile")))


def test_a_gain_given_to_a_running_stream_flushes_the_old_samples(tmp_path, monkeypatch):
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(rate=1e6)
        sdr.start_rx()
        flushed = []
        real = sdr.set_rx_gain
        monkeypatch.setattr(sdr, "set_rx_gain", lambda g, **kw: flushed.append(kw["flush"]) or real(g, **kw))
        pysdrlib.record(sdr, tmp_path / "a.cfile", gain=units.dB(30), samples=10)
        assert flushed == [True]


@pytest.mark.parametrize("args", [("--set", "foo=1"), ("--arg", "bad=1"), ("--init", "bad=1"), ("-f", "f16", "--sigmf")])
def test_mistakes_are_messages(tmp_path, args):
    assert "error" in str(record("sim", "-n", "10", *args, "-o", str(tmp_path / "a.cfile")))


def test_names_stay_text():
    from pysdrlib.options import parse_setting
    for key in ("name", "path", "serial", "host", "rx_antenna"):
        assert parse_setting(f"{key}=5G") == (key, "5G")
    assert parse_setting("rate=5M") == ("rate", 5e6)


def test_a_log_message_makes_way_too(monkeypatch):
    import io
    import logging
    from pysdrlib.status import Status

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr("pysdrlib.status.redraws", lambda stream: True)
    stream = Terminal()
    before = logging.getLogRecordFactory()
    with Status(lambda: "working", stream=stream) as status:
        status.draw()
        logging.getLogger("pysdrlib.test").warning("clipped")
        assert stream.getvalue().endswith("\x1b[1F\x1b[J")
    assert logging.getLogRecordFactory() is before


def test_recording_a_replay_over_itself_is_refused_without_a_suffix(tmp_path):
    from pysdrlib import FileSink
    with FileSink(tmp_path / "cap.sigmf", rate=1e6) as out:
        out.write(np.zeros(1000, np.complex64))
    with pysdrlib.open("file", path=str(tmp_path / "cap.sigmf-data")) as sdr:
        sdr.initialize()
        with pytest.raises(ValueError, match="would erase it"):
            pysdrlib.record(sdr, tmp_path / "cap", samples=100, sigmf=True)
    assert (tmp_path / "cap.sigmf-data").stat().st_size == 8000


@pytest.mark.parametrize("name, size", [("a.cs16", 4000), ("a.cu8", 2000), ("a.cfile", 8000), ("a.raw", 8000)])
def test_the_command_writes_the_format_the_extension_names(tmp_path, name, size):
    out = tmp_path / name
    subprocess.run([sys.executable, "-m", "pysdrlib.cli", "record", "sim", "--rate", "1M", "-o", str(out), "-n", "1000"],
                   check=True, capture_output=True, timeout=60)
    assert out.stat().st_size == size


def test_add_record_command_records(tmp_path):
    ap = argparse.ArgumentParser()
    parser = options.add_record_command(ap.add_subparsers(required=True))
    out = tmp_path / "a.cfile"
    args = ap.parse_args(["record", "sim", "--rate", "1e6", "-o", str(out), "-n", "1000"])
    assert parser.prog.endswith("record")
    assert args.run(args) == 0
    assert out.stat().st_size == 8000
