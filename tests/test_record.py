"""`pysdrlib record`: a radio attached here to a file, on the simulated one"""
import numpy as np
import pytest

import pysdrlib
from pysdrlib import cli


def record(*args):
    with pytest.raises(SystemExit) as exit:
        cli.main(["record", *args])
    return exit.value.code


def test_records_sigmf_with_auto_gain(tmp_path, capsys):
    out = tmp_path / "a.sigmf"
    assert record("sim", "--freq", "433e6", "--rate", "1e6", "--rx-gain", "auto", "--headroom", "6", "-f", "ci8",
                  "-n", "50000", "-o", str(out)) == 0
    text = capsys.readouterr().out
    assert "auto gain:" in text and "wrote 50,000 samples" in text
    f = pysdrlib.File(out, scale=True)
    assert f.max_samp == 50_000 and f.rate == 1e6 and f.freq == 433e6 and f.meta.raw["global"]["core:hw"].startswith("Sim")

    with pysdrlib.open("sim") as sdr:   # the gain recorded is find_gain's, less the headroom
        sdr.initialize(cf=433e6, Fs=1e6)
        sdr.find_gain(headroom_db=6)
        assert f.meta.context.gains == sdr.get_rx_gains_db()


def test_records_raw_with_a_gain_and_a_setting(tmp_path, capsys):
    out = tmp_path / "a.cfile"
    assert record("sim", "--rate", "1e6", "--rx-gain", "0.5", "--set", "rx_if_gain=5", "-n", "1000", "-o", str(out)) == 0
    assert "set_rx_if_gain(5) -> 5" in capsys.readouterr().out
    assert np.fromfile(out, dtype=np.complex64).size == 1000


@pytest.mark.parametrize("args, message", [
    (("sim",), "stop condition"),
    (("sim", "-n", "10", "-f", "cx99"), "unknown format"),
    (("sim", "-n", "10", "--rx-gain", "high"), "--rx-gain"),
    (("sim", "-n", "10", "--headroom", "3"), "--headroom"),
    (("sim", "-n", "10", "--rx-gain", "auto", "--headroom", "-3"), "--headroom"),
    (("sim", "-n", "10", "--rx-gain", "auto", "--set", "rx_if_gain=3"), "overwrite"),
    (("-n", "10"), "device type"),
    (("nosuch", "-n", "10"), "no driver"),
    (("sim", "--label", "no such radio", "-n", "10"), "no sim attached"),
])
def test_what_is_wrong_is_said_and_nothing_is_written(tmp_path, args, message):
    out = tmp_path / "a.cfile"
    assert message in str(record(*args, "-o", str(out)))
    assert not out.exists()


def test_a_radio_chosen_by_label(tmp_path, monkeypatch):
    from pysdrlib import devices
    info = devices.DeviceInfo("sim", "Bench radio", serial="ab12")
    monkeypatch.setattr(devices, "find", lambda driver=None: [info])
    out = tmp_path / "a.cfile"
    assert record("--label", "bench", "--serial", "12", "-n", "100", "-o", str(out)) == 0
    assert out.stat().st_size == 800
