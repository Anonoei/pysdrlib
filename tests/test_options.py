"""Naming a radio: gains, targets and the command line options"""
import argparse

import pytest

import pysdrlib
from pysdrlib import options, targets, units
from pysdrlib.cli import main


@pytest.mark.parametrize("text,gain", [("0.5", 0.5), (0, 0.0), ("auto", "auto"), ("30dB", units.dB(30)), (" -3 db ", units.dB(-3))])
def test_parse_gain(text, gain):
    assert units.parse_gain(text) == gain


@pytest.mark.parametrize("text", ["30", "1.5", "-0.1", "nan", "loud", "dB", True, None])
def test_parse_gain_refuses(text):
    with pytest.raises(units.UnitError, match="30dB"):
        units.parse_gain(text)


def test_is_target():
    assert all(map(targets.is_target, ("sim@1", "host/sim-0", "tcpiq://:1234")))
    assert not targets.is_target("sim") and not targets.is_target(None)


def test_parse_tcpiq():
    assert targets.parse_tcpiq("tcpiq://host:12") == {"host": "host", "port": 12}
    assert targets.parse_tcpiq("tcpiq://:0") == {"listen": True, "port": 0}
    for bad in ("tcpiq://host", "tcpiq://host:99999", "tcpiq://h:1/x", "tcp://h:1", "tcpiq://u@h:1"):
        with pytest.raises(ValueError):
            targets.parse_tcpiq(bad)


def test_open_takes_a_tcpiq_url():
    with pysdrlib.open("tcpiq://:0") as sdr:
        assert sdr.NAME == "TCP IQ" and sdr.port > 0


def parse(argv, **kwargs):
    ap = argparse.ArgumentParser()
    options.add_device_args(ap, **kwargs)
    return ap.parse_args(argv)


def test_options_open_a_driver_and_a_target():
    args = parse(["--radio", "sim", "--init", "channels=2"], flag="--radio")
    with options.open_device(args, args.device) as sdr:
        assert sdr.NAME == "Simulated"
    args = parse(["tcpiq://:0"])
    with options.open_device(args, args.device) as sdr:
        assert sdr.NAME == "TCP IQ"


def test_options_without_settings():
    args = parse([], flag="--radio", dest="radio", settings=False)
    assert args.radio is None and not hasattr(args, "init")
    with pytest.raises(SystemExit, match="--serial or --label"):
        options.open_device(args, args.radio)


def test_options_refuse_a_label_with_a_target():
    args = parse(["tcpiq://host:1", "--label", "x"])
    with pytest.raises(SystemExit, match="--label"):
        options.open_device(args, args.device)


def test_record_takes_a_target(tmp_path):
    out = tmp_path / "out.cf32"
    with pytest.raises(SystemExit) as done:
        main(["record", "tcpiq://127.0.0.1:1", "--arg", "timeout=0.2", "--rate", "1M", "-n", "1", "-o", str(out)])
    assert "error:" in str(done.value.code) and "127.0.0.1" in str(done.value.code)


def test_options_refuse_a_serial_with_tcpiq():
    args = parse(["tcpiq://:0", "--serial", "x"])
    with pytest.raises(SystemExit, match="--serial"):
        options.open_device(args, args.device)


@pytest.fixture
def server():
    pytest.importorskip("zmq")
    from pysdrlib.remote import Server
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as s:
        s.open_device("sim")
        yield s


def target(server, name):
    return f"{server.endpoint}/{name}"


def record(*args):
    with pytest.raises(SystemExit) as done:
        main(["record", *args])
    return done.value.code


def hosted(server):
    from pysdrlib.remote import Client
    with Client(server.endpoint) as client:
        return {d["id"]: d for d in client.list()}


@pytest.mark.parametrize("settings", [[], ["--freq", "200M", "--rx-gain", "10dB"]])
def test_record_a_hosted_device_and_leave_it_hosted(server, tmp_path, settings):
    out = tmp_path / "a.sigmf"
    assert record(target(server, "sim-0"), *settings, "-n", "1000", "-o", str(out)) == 0
    assert list(hosted(server)) == ["sim-0"] and not hosted(server)["sim-0"]["controlled"]
    if settings:
        assert pysdrlib.File(out).freq == 200e6


def test_a_hosted_device_someone_controls_is_only_watched(server, tmp_path):
    holder = pysdrlib.open(target(server, "sim-0"))
    try:
        holder.claim()
        holder.set_rx_gain(units.dB(7))
        holder.start_rx()
        gain = holder.get_rx_gain_db()
        out = str(tmp_path / "a.cf32")
        assert record(target(server, "sim-0"), "-n", "1000", "-o", out) == 0
        assert "error:" in record(target(server, "sim-0"), "--freq", "200M", "-n", "1000", "-o", out)
        assert holder.get_rx_gain_db() == gain and holder.state["rx"]
    finally:
        holder.detach()


def test_a_server_alone_names_no_radio(server, tmp_path):
    assert "name a radio" in record(f"{server.endpoint}/", "-n", "10", "-o", str(tmp_path / "a.cf32"))


def test_a_type_on_a_server_takes_the_open_arguments(server, tmp_path):
    out = str(tmp_path / "a.cf32")
    assert record(target(server, "sim"), "--init", "channels=2", "--rate", "1M", "-n", "1000", "-o", out) == 0
    assert list(hosted(server)) == ["sim-0"]   # (the one it opened is closed again)
    assert "--init and --arg" in record(target(server, "sim-0"), "--arg", "x=1", "-n", "10", "-o", out)
