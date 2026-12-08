"""What a first-time user meets: `pysdrlib info`, `bench`, `completion`, the bare command, and errors that say what to
do next"""
import json
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

import pysdrlib
from pysdrlib import bench, cli, info, devices, err
from pysdrlib._cli import completion, record


def test_bare_command_prints_the_help_and_succeeds(capsys):
    assert cli.main([]) == 0
    out = capsys.readouterr().out
    assert "usage: pysdrlib" in out and "info" in out and "required" not in out


def test_version(capsys):
    with pytest.raises(SystemExit) as exit:
        cli.main(["--version"])
    assert exit.value.code == 0 and pysdrlib.__version__ in capsys.readouterr().out


def test_info_has_every_part_and_is_json(capsys):
    with pytest.raises(SystemExit) as exit:
        cli.main(["info", "--json"])
    assert exit.value.code == 0
    d = json.loads(capsys.readouterr().out)
    assert set(d) == {"pysdrlib", "extensions", "libraries", "udev", "images", "radios", "optional", "environment", "todo"}
    assert d["pysdrlib"]["version"] == pysdrlib.__version__ and "base" in d["extensions"]
    assert "hackrf" in d["libraries"]


def test_info_text_ends_with_what_to_do(monkeypatch):
    d = info.info()
    d["libraries"]["hackrf"]["kind"] = None
    d["udev"] = {"needed": True, "installed": False, "file": "/etc/udev/rules.d/60-pysdrlib.rules"}
    d["optional"]["pyzmq"] = None
    d["todo"] = info.todo(d)
    fixes = dict(d["todo"])
    assert any("pysdrlib build" in fix and "hackrf" in fix for fix in fixes.values())
    assert any("udev --install" in fix for fix in fixes.values())
    assert "pip install 'pysdrlib[remote]'" in fixes.values()
    lines = info.text(d)
    assert "To do:" in lines and lines[-1].startswith("  ")


def test_info_says_ready_when_nothing_is_left(monkeypatch):
    d = info.info()
    d["todo"] = []
    assert info.text(d)[-1] == "Ready."


def test_a_stale_library_has_one_fix():
    d = {"pysdrlib": {"kind": "installed"}, "extensions": {}, "udev": {"needed": False},
         "libraries": {"uhd": {"kind": "stale"}, "extio": {"kind": "stale"}}, "radios": {"unanswered": []},
         "optional": {"pyzmq": "1"}}
    assert info.todo(d) == [("vendor library built from older sources: uhd, extio", "pysdrlib build --all")]


def test_bench_formats_reports_each_format():
    said = []
    out = bench.formats(say=said.append, size=1 << 12)
    assert set(out) == set(bench.FORMATS) and len(said) == len(bench.FORMATS)
    assert all(v["read"] > 0 and v["write"] > 0 for v in out.values())


def test_bench_recording_is_the_lesser_of_encoding_and_drive(tmp_path):
    out = bench.recording(tmp_path, drive_mb_s=8.0, say=lambda *_: None, size=1 << 12)
    assert out["cf32"]["drive"] == 1 and out["cf32"]["rate"] <= out["cf32"]["encode"]
    assert list(tmp_path.iterdir()) == []   # (nothing left behind)


def _bash_runs():
    """A bash that runs: Windows' own `bash` is WSL's, which says so and fails without a Linux installed"""
    try:
        return shutil.which("bash") is not None and subprocess.run(["bash", "-c", "true"], capture_output=True,
                                                                  timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@pytest.mark.skipif(not _bash_runs(), reason="no bash that runs")
def test_completion_is_valid_bash_and_knows_the_drivers():
    text = completion.script("bash")
    assert subprocess.run(["bash", "-n"], input=text, text=True).returncode == 0
    assert "record) words=" in text and "hackrf" in text and "--format" in text and "uhd" in text
    assert completion.script("zsh").startswith("autoload -U +X bashcompinit")


def test_no_device_says_where_to_look(monkeypatch):
    monkeypatch.setattr(devices, "unanswered", lambda *a, **k: [])
    monkeypatch.setattr(devices, "unbuilt", lambda: [])
    assert "pysdrlib ls" in devices.why_none() and "sim" in devices.why_none()
    assert "sim" not in devices.why_none("hackrf")


def test_no_device_names_the_radio_that_did_not_answer(monkeypatch):
    silent = [{"driver": "hackrf", "serial": "abc", "path": "3-2", "what": "HackRF One",
               "reason": "this user may not open it (`pysdrlib udev` writes the rule)"},
              {"driver": "rtl_sdr", "serial": None, "path": "1-1", "what": "RTL2838", "reason": "x"}]
    monkeypatch.setattr(devices, "unanswered", lambda *a, **k: silent)
    hint = devices.why_none("hackrf")
    assert "HackRF One on USB 3-2" in hint and "udev" in hint and "RTL2838" not in hint


def test_no_device_names_a_missing_library(monkeypatch):
    monkeypatch.setattr(devices, "unanswered", lambda *a, **k: [])
    monkeypatch.setattr(devices, "unbuilt", lambda: ["uhd"])
    assert "pysdrlib build uhd" in devices.why_none("uhd")
    assert "pysdrlib ls" in devices.why_none("hackrf")


def test_a_driver_that_finds_none_gets_the_hint(monkeypatch):
    monkeypatch.setattr(devices, "why_none", lambda driver=None: "HINT")
    monkeypatch.setattr(devices, "_on_usb", lambda driver: True)
    class Nothing:
        def open(self, **kw):
            raise err.NoDevice("No Nothing devices found!")
    monkeypatch.setattr(devices, "device", lambda driver, **init: Nothing())
    with pytest.raises(err.NoDevice, match=r"No Nothing devices found! \(HINT\)"):
        devices.open_here("nothing")
    monkeypatch.setattr(devices, "_on_usb", lambda driver: False)   # (a stream, a file: nothing to plug in)
    with pytest.raises(err.NoDevice, match=r"found!$"):
        devices.open_here("nothing")


def test_record_says_what_it_will_write_and_when_it_stops():
    fmt = SimpleNamespace(name="ci16", bytes=4)
    args = SimpleNamespace(samples=None, time=None, size=None, channel=(0,))
    assert record.plan(args, fmt, 2e6) == "recording ci16, 8 MB/s, until Ctrl-C"
    args = SimpleNamespace(samples=1000, time=5.0, size=None, channel=(0, 1))
    line = record.plan(args, fmt, 2e6)
    assert "16 MB/s (2 channels)" in line and "until 1,000 samples or 5 s (or Ctrl-C)" in line


def test_record_and_client_rx_take_init_and_arg_once():
    parser = cli.build_parser()
    for argv in (["record", "sim", "-o", "x.cfile", "--init", "channels=2", "--arg", "a=1"],):
        args = parser.parse_args(argv)
        assert args.init == ["channels=2"] and args.arg == ["a=1"]
    args = parser.parse_args(["client", "host", "rx", "sim", "-o", "x.cfile", "--init", "channels=2"])
    assert args.init == ["channels=2"]


def test_udev_install_runs_itself_through_sudo(monkeypatch, capsys):
    from pysdrlib import udev
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(udev.os, "geteuid", lambda: 1000, raising=False)   # (not on Windows)
    monkeypatch.setattr(udev.shutil, "which", lambda name: "/usr/bin/sudo")
    ran = []
    monkeypatch.setattr(udev.subprocess, "run", lambda cmd, **k: ran.append(cmd) or SimpleNamespace(returncode=0))
    assert udev.run(SimpleNamespace(install=True, group="plugdev")) == 0
    assert ran == [["sudo", sys.executable, "-m", "pysdrlib", "udev", "--install", "--group", "plugdev"]]
    assert "takes root" in capsys.readouterr().out
