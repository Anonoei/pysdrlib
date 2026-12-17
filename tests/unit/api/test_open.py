"""pysdrlib.open choosing among the radios attached here, and options' --remote"""
import argparse

import pytest

import pysdrlib
from pysdrlib import err, options
from pysdrlib.devices import DeviceInfo


@pytest.fixture(autouse=True)
def _mdns_alone(mdns_alone):
    yield


@pytest.fixture
def attached(monkeypatch):
    infos = [DeviceInfo("sim", "Sim A", "AAA", 0, {"serial": "AAA"}), DeviceInfo("sim", "Sim B", "BBB", 1, {"serial": "BBB"})]
    monkeypatch.setattr("pysdrlib.devices.find", lambda *a, **k: list(infos))


def test_a_radio_is_picked(attached):
    with pysdrlib.open() as sdr:
        assert sdr.state["open"] and sdr.granted is None
    with pysdrlib.open(label="sim b") as sdr:
        assert sdr.state["open"]
    with pysdrlib.open("sim", need={"rate": 1e6}, want={"rate": 2e6}) as sdr:
        assert sdr.granted == {"rate": 2e6}


def test_none_that_will_do_says_why(attached):
    with pytest.raises(err.NoDevice, match="Sim A: cannot tune"):
        pysdrlib.open(need={"freq": 500e9})
    with pytest.raises(err.NoDevice, match="label 'nothing'"):
        pysdrlib.open(label="nothing")


def test_remote_option():
    pytest.importorskip("zmq")
    from pysdrlib.remote import Server
    ap = argparse.ArgumentParser()
    options.add_device_args(ap)
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=30) as s:
        args = ap.parse_args(["--remote", s.endpoint, "sim"])
        with options.open_device(args, args.device) as dev:
            assert dev.id == "sim-0" and dev.is_controller
    args = ap.parse_args(["--remote", "host", "other/sim"])
    with pytest.raises(ValueError, match="--remote"):
        options.open_device(args, args.device)


def test_capabilities_without_opening():
    assert pysdrlib.capabilities("sim").channels["rx"] == 1
    pytest.importorskip("zmq")
    from pysdrlib.remote import Server
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=30) as s:
        assert pysdrlib.capabilities(f"{s.endpoint}/sim").rates
        assert not s.workers
        s.open_device("sim", kwargs={"channels": 2})
        assert pysdrlib.capabilities(f"{s.endpoint}/sim-0").channels["rx"] == 2
        with pytest.raises(err.NoDevice):
            pysdrlib.capabilities(f"{s.endpoint}/nothing")


def test_options_choose_as_open_does_simulated_radios_too(monkeypatch):
    seen = []
    def find(driver=None, virtual=False, **kwargs):
        seen.append(virtual)
        return [DeviceInfo("sim", "Sim A", "AAA", 0, {"serial": "AAA"})] if virtual else []
    monkeypatch.setattr("pysdrlib.devices.find", find)
    ap = argparse.ArgumentParser()
    options.add_device_args(ap)
    args = ap.parse_args(["sim", "--label", "sim a", "--init", "channels=2"])
    with options.open_device(args, args.device) as sdr:
        assert sdr.caps.channels["rx"] == 2
    assert seen == [True]
    args = ap.parse_args(["--label", "sim a"])
    with pytest.raises(err.NoDevice, match="label 'sim a'"):
        options.open_device(args, args.device)


def test_a_setting_without_a_value_is_refused():
    with pytest.raises(ValueError, match="KEY=VALUE"):
        options.parse_setting("rate")
    ap = argparse.ArgumentParser()
    options.add_device_args(ap)
    args = ap.parse_args(["sim", "--arg", "x"])
    with pytest.raises(ValueError, match="KEY=VALUE"):
        options.open_device(args, args.device)


def test_quiet_holds_what_is_printed_to_stderr(capfd, caplog, monkeypatch):
    import logging
    import os

    from pysdrlib import devices
    def noisy(*args, **kwargs):
        os.write(2, b"vendor library: probing usb\n")
        return []
    monkeypatch.setattr(devices, "_library_ready", lambda name, build: name == "sim")
    monkeypatch.setattr(devices.get("sim"), "find", noisy)
    with caplog.at_level(logging.DEBUG, logger="pysdrlib"):
        assert pysdrlib.find(quiet=True) == [] and pysdrlib.discover(quiet=True, servers="") == []
    assert "probing usb" not in capfd.readouterr().err
    assert any("probing usb" in r.getMessage() for r in caplog.records)
