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


def test_parse_stream():
    assert targets.parse_stream("tcpiq://host:12") == ("tcpiq", {"host": "host", "port": 12})
    assert targets.parse_stream("tcpiq://:0") == ("tcpiq", {"listen": True, "port": 0})
    assert targets.parse_stream("udpiq://:5004") == ("udpiq", {"port": 5004})
    assert targets.parse_stream("udpiq://239.1.2.3:5004") == ("udpiq", {"host": "239.1.2.3", "port": 5004})
    for bad in ("tcpiq://host", "tcpiq://host:99999", "tcpiq://h:1/x", "tcp://h:1", "tcpiq://u@h:1", "udpiq://h"):
        with pytest.raises(ValueError):
            targets.parse_stream(bad)
    assert targets.is_stream("udpiq://:1") and not targets.is_stream("host/sim-0") and not targets.is_stream(None)


def test_open_takes_a_tcpiq_url():
    with pysdrlib.open("tcpiq://:0") as sdr:
        assert sdr.NAME == "TCP IQ" and sdr.port > 0


def test_open_takes_a_udpiq_url():
    with pysdrlib.open("udpiq://127.0.0.1:0") as sdr:
        assert sdr.NAME == "UDP IQ" and sdr.port > 0
    req = options.request({}, "udpiq://:0")
    assert req.server is None
    with req.open() as sdr:
        assert sdr.NAME == "UDP IQ"
    with pytest.raises(ValueError, match="--serial"):
        options.request({"serial": "x"}, "udpiq://:0")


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
    assert options.request(args, args.radio) == options.Request()


def test_options_refuse_a_label_with_a_target():
    args = parse(["tcpiq://host:1", "--label", "x"])
    with pytest.raises(ValueError, match="--label"):
        options.open_device(args, args.device)


def test_record_takes_a_target(tmp_path):
    out = tmp_path / "out.cf32"
    with pytest.raises(SystemExit) as done:
        main(["record", "tcpiq://127.0.0.1:1", "--arg", "timeout=0.2", "--rate", "1M", "-n", "1", "-o", str(out)])
    assert "error:" in str(done.value.code) and "127.0.0.1" in str(done.value.code)


def test_options_refuse_a_serial_with_tcpiq():
    args = parse(["tcpiq://:0", "--serial", "x"])
    with pytest.raises(ValueError, match="--serial"):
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


@pytest.mark.parametrize("settings", [[], ["--freq", "200M", "--gain", "10dB"]])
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


def test_a_server_alone_picks_the_radio(server, tmp_path):
    assert record(f"{server.endpoint}/", "-n", "10", "-o", str(tmp_path / "a.cf32")) == 0


def test_a_type_on_a_server_takes_the_open_arguments(server, tmp_path):
    out = str(tmp_path / "a.cf32")
    assert record(target(server, "sim"), "--init", "channels=2", "--rate", "1M", "-n", "1000", "-o", out) == 0
    assert list(hosted(server)) == ["sim-0"]   # (the one it opened is closed again)
    assert "--init and --arg" in record(target(server, "sim-0"), "--arg", "x=1", "-n", "10", "-o", out)


def test_several_flags_and_a_dict_of_options():
    args = parse(["-d", "sim", "--init", "channels=2"], flag=("-d", "--device"))
    assert options.request(args, args.device) == options.Request("sim", init={"channels": 2})
    req = options.request({"device": "sim", "remote": "radiohost:5556", "serial": "12"}, "sim@ab")
    assert req.target == "radiohost:5556/sim@ab" and req.serial == "12" and req.server == "tcp://radiohost:5556"
    with pytest.raises(ValueError, match="KEY=VALUE"):
        options.request({"init": ["x"]}, "sim")
    with pytest.raises(ValueError):
        options.request({}, "tcpiq://host")


def test_a_radio_named_nowhere_is_the_environments(monkeypatch):
    monkeypatch.setenv(options.RADIO_ENV, "sim")
    with options.open_device(parse([]), None) as sdr:
        assert sdr.NAME == "Simulated"
    with pysdrlib.open() as sdr:
        assert sdr.NAME == "Simulated"


def test_on_and_off_are_booleans():
    assert options.parse_setting("bias_t=on") == ("bias_t", True)
    assert options.parse_setting("bias_t=Off") == ("bias_t", False)


def test_tune_sets_what_the_options_say():
    ap = argparse.ArgumentParser()
    options.add_tuning_args(ap)
    args = ap.parse_args(["--freq", "433.92M", "--rate", "1M", "--gain", "10dB", "--set", "rx_if_gain=5"])
    said = []
    with pysdrlib.open("sim") as sdr:
        assert options.tune(sdr, args, say=said.append) == {}
        assert sdr.get_rx_freq() == 433.92e6 and sdr.get_rx_sample_rate() == 1e6
        assert any("rx_if_gain" in line for line in said) and any("freq=433,920,000" in line for line in said)
        with pytest.raises(ValueError, match="no setting"):
            options.tune(sdr, ap.parse_args(["--set", "nothing=1"]))
        with pytest.raises(ValueError, match="no channel 3"):
            options.tune(sdr, args, channels=(3,))
    with pytest.raises(ValueError, match="--headroom"):
        options.check_tuning(ap.parse_args(["--headroom", "3"]))


def test_antenna_per_channel():
    from pysdrlib.sim import Device
    ap = argparse.ArgumentParser()
    options.add_tuning_args(ap)
    d = Device(realtime=False, channels=2)
    d.open()
    try:
        d.caps.antennas = {"rx": ["TX/RX", "RX2"], "tx": []}
        d._set_antenna = lambda *a, **k: None
        options.tune(d, ap.parse_args(["--antenna", "TX/RX,RX2"]), channels=(0, 1))
        assert (d.get_rx_antenna(0), d.get_rx_antenna(1)) == ("TX/RX", "RX2")
        options.tune(d, ap.parse_args(["--antenna", "RX2"]), channels=(0, 1))   # one name: every channel
        assert (d.get_rx_antenna(0), d.get_rx_antenna(1)) == ("RX2", "RX2")
        options.tune(d, ap.parse_args(["--antenna", "auto"]), channels=(0, 1))   # by frequency again
        with pytest.raises(ValueError, match="one per channel"):
            options.tune(d, ap.parse_args(["--antenna", "TX/RX,RX2"]), channels=(0,))
        with pytest.raises(ValueError, match="no receive antenna 'nope'"):
            options.tune(d, ap.parse_args(["--antenna", "nope"]))
    finally:
        d.close()
    assert options.antennas_for({"antenna": "A"}, (0, 1)) == {0: "A", 1: "A"} and options.antennas_for({}, (0,)) == {}


def test_servers_are_addresses_once_each():
    assert targets.servers("a, b:5556 a/") == ["tcp://a:5555", "tcp://b:5556"]
    assert targets.servers(["a", "tcp://a:5555"]) == ["tcp://a:5555"]
    with pytest.raises(ValueError, match="without a radio"):
        targets.servers("radiohost/hackrf")


def test_open_any_of_the_servers_given(server):
    with pysdrlib.open("*/", servers=[server.endpoint], need={"rate": 1e6}) as sdr:
        assert sdr.id == "sim-0"


def test_a_server_of_one_type_opens_it_when_nothing_is_attached(monkeypatch):
    pytest.importorskip("zmq")
    from pysdrlib.remote import Server
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as s:
        with pysdrlib.open(f"{s.endpoint}/") as sdr:
            assert sdr.id == "sim-0" and sdr.is_controller


def test_ls_lists_a_servers_radios(server, capsys):
    with pytest.raises(SystemExit) as done:
        main(["ls", "--servers", server.endpoint])
    assert not done.value.code
    out = capsys.readouterr().out
    assert f"{targets.short(server.endpoint)}/sim-0" in out and "sim-0 sim on" in out and "(idle, free)" in out
    with pytest.raises(SystemExit, match="without a radio"):
        main(["ls", "--servers", "radiohost/sim"])


def test_a_setting_the_radio_refuses_is_a_value_error():
    with pysdrlib.open("sim") as sdr:
        with pytest.raises(ValueError, match="set_rx_freq"):
            options.apply_settings(sdr, [("rx_freq", 1e12)])


def test_a_wish_is_ignored_for_a_stream_and_a_need_is_not():
    import pysdrlib
    from pysdrlib import options
    req = options.Request(target="tcpiq://127.0.0.1:1")
    assert req.resolved == "tcpiq://127.0.0.1:1"
    with pytest.raises(ValueError, match="need"):
        req.open(need={"rate": 1e6})
    with pytest.raises(ValueError, match="need"):
        pysdrlib.open("tcpiq://127.0.0.1:1", need={"rate": 1e6})
    with pysdrlib.open("udpiq://127.0.0.1:0", want={"rate": 1e6}) as sdr:   # (a wish: nothing to choose among)
        assert type(sdr).__name__ == "UdpIq"
    with options.Request(target="udpiq://127.0.0.1:0").open(want={"rate": 1e6}) as sdr:
        assert type(sdr).__name__ == "UdpIq"


def test_resolved_is_the_target_or_the_environments(monkeypatch):
    from pysdrlib import options
    monkeypatch.setenv("PYSDRLIB_RADIO", " sim ")
    assert options.Request().resolved == "sim" and options.Request(target="hackrf").resolved == "hackrf"
    assert options.Request(serial="S").resolved is None   # (a serial alone: the environment is not asked)
    monkeypatch.delenv("PYSDRLIB_RADIO")
    assert options.Request().resolved is None
