"""A start by the computer's clock is made early by what the radio takes: measured once (`pysdrlib calibrate latency`), kept in
a `frontends.json` entry, and there from the first start"""
import json

import pytest

import pysdrlib
from pysdrlib import err
from pysdrlib.remote import frontends


def test_a_radio_is_told_how_long_its_starts_take():
    with pysdrlib.open("sim") as sdr:
        assert sdr.tx_start_latency == 0.0 and sdr.rx_start_latency is None
        sdr.set_start_latency(rx=0.002, tx=-0.0004)
        assert (sdr.rx_start_latency, sdr.tx_start_latency) == (0.002, -0.0004)
        sdr.set_start_latency(rx=0.003)   # (None leaves the other)
        assert (sdr.rx_start_latency, sdr.tx_start_latency) == (0.003, -0.0004)
        with pytest.raises(err.InvalidValue):
            sdr.set_start_latency(tx=float("nan"))


def test_the_file_gives_the_first_start_its_latency():
    got = frontends.parse({"radio": [{"driver": "sim", "rx_start_latency": 0.0012, "tx_start_latency": -0.0004}]})
    with pysdrlib.open("sim") as sdr:
        frontends.apply_to(sdr, got.profile_for("sim"))
        assert (sdr.rx_start_latency, sdr.tx_start_latency) == (0.0012, -0.0004)
    with pytest.raises(ValueError):
        frontends.parse({"radio": [{"driver": "sim", "tx_start_latency": "fast"}]})


def test_a_radio_that_starts_by_its_own_clock_has_none_to_give():
    from pysdrlib.base.device import Device
    assert Device.tx_start_latency.fget(object()) is None
    with pytest.raises(err.NotSupported):
        Device.set_start_latency(type("D", (), {"NAME": "x"})())


def test_the_receive_start_is_measured_and_kept():
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        out = sdr.measure_rx_start_latency(repeat=3)
        assert len(out["runs"]) == 3 and out["seconds"] >= 0 and sdr.rx_start_latency == out["seconds"]
        assert not sdr.state["rx"]


def test_the_command_measures_and_saves_in_the_radios_entry(tmp_path, capsys):
    from pysdrlib import cli
    path = tmp_path / "frontends.json"
    path.write_text(json.dumps({"radio": [{"driver": "hackrf", "serial": "A"}], "include": []}))
    with pytest.raises(SystemExit) as done:
        cli.main(["calibrate", "latency", "rx", "sim", "--rate", "1M", "--repeat", "3", "--save", str(path)])
    assert done.value.code == 0
    assert "rx_start_latency" in capsys.readouterr().out
    data = json.loads(path.read_text())
    assert data["radio"][0] == {"driver": "hackrf", "serial": "A"}   # (another radio's entry stays)
    assert data["radio"][1]["driver"] == "sim" and data["radio"][1]["rx_start_latency"] >= 0
    with pytest.raises(SystemExit):
        cli.main(["calibrate", "latency", "rx", "sim", "--rate", "1M", "--repeat", "2", "--save", str(path)])
    assert len(json.loads(path.read_text())["radio"]) == 2   # (the same entry again)


def test_a_client_reads_the_servers_start_latencies():
    from pysdrlib.remote import Server
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as server:
        with pysdrlib.open(f"{server.endpoint.removeprefix('tcp://')}/sim") as sdr:
            sdr.set_start_latency(rx=0.002, tx=-0.0004)
            assert (sdr.rx_start_latency, sdr.tx_start_latency) == (0.002, -0.0004)
            assert sdr.tx_pipeline()["total"] > 0
