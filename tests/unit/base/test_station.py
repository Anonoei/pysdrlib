"""A radio's station information: transmit disabled, level table, notes, and the frontends keys that give them"""
import json

import pytest

import pysdrlib
from pysdrlib import cli, err
from pysdrlib.base.caps import Chain, chain_from_json, from_json
from pysdrlib.base.stream import RxContext
from pysdrlib.remote import frontends


@pytest.fixture
def sim():
    sdr = pysdrlib.open("sim", transmit=True)
    yield sdr
    sdr.close()


def test_a_unit_with_transmit_disabled_does_not_transmit(sim):
    from pysdrlib.base.caps import Chain
    sim.set_chains([Chain(direction="rx"), Chain(direction="tx")])
    sim.start_tx()
    sim.disable_tx()
    assert not sim.state["tx"] and sim.caps.channels["tx"] == 0
    assert all(c.direction == "rx" for c in sim.caps.chains)
    with pytest.raises(err.NotSupported):
        sim.start_tx()
    with pytest.raises(err.NotSupported):
        sim.set_tx_pa_gain(3)                  # nor does a driver's own gain setter
    sim.initialize(freq=433e6, rate=1e6)       # the receiver as before
    sim.disable_tx(False)
    assert {c.direction for c in sim.caps.chains} == {"rx", "tx"}
    sim.start_tx()


def test_station_shows_in_caps_and_survives_json(sim):
    sim.set_station(notes="roof", calibrated="2026-12-01", max_input_dbm=-15)
    got = from_json(json.loads(json.dumps(sim.caps.json()))).station
    assert got["notes"] == "roof" and got["max_input_dbm"] == -15
    sim.set_station()
    assert sim.caps.station == {}
    with pytest.raises(TypeError):
        sim.set_station(colour="red")


def test_level_table_gives_the_calibration_that_fits(sim):
    sim.set_rx_freq(433e6)
    sim.set_rx_gain(pysdrlib.units.dB(16))
    gain = sum(sim.get_rx_gains_db().values())
    sim.set_level_table([{"freq": 433e6, "span": 20e6, "gain_db": gain, "offset_db": -50, "accuracy": 1}])
    got = sim.get_level_calibration()
    assert got["offset_db"] == -50 and got["holds"]
    sim.set_rx_freq(915e6)
    assert sim.get_level_calibration() is None


def test_a_chain_gain_is_interpolated_and_gives_the_level_at_the_antenna():
    chain = Chain(gain_db=[[12e9, 48], [10e9, 52]], azimuth=140, height=6, notes="dish")
    assert [chain.gain_at(f) for f in (9e9, 11e9, 13e9)] == [52, 50, 48]
    assert chain_from_json(json.loads(json.dumps(chain.json()))) == chain
    assert Chain(gain_db=-3).gain_at() == -3 and Chain().gain_at(1e9) is None
    with pytest.raises(ValueError):
        Chain(gain_db=[[1e9, 1], [1e9, 2]])
    ctx = RxContext(**{**RxContext().__dict__, "freq": 11e9, "level_offset": -40, "chain": chain})
    assert ctx.antenna_level_offset == -90


FILE = {"radio": [{"driver": "sim", "description": "bench", "ppm": 1.5, "ppm_accuracy": 0.1, "notes": "n",
                   "location": "roof", "tx": False, "max_input_dbm": -15,
                   "level": [{"freq": 433e6, "span": 20e6, "gain_db": 10, "offset_db": -50}]},
                  {"driver": "hackrf"}]}


def test_the_file_sets_up_the_radio():
    got = frontends.parse(FILE)
    sdr = pysdrlib.open("sim", transmit=True)
    try:
        frontends.apply_to(sdr, got.profile_for("sim"))
        assert sdr.get_freq_correction() == 1.5
        assert sdr.caps.station["location"] == "roof" and sdr.caps.station["max_input_dbm"] == -15
        with pytest.raises(err.NotSupported):
            sdr.start_tx()
    finally:
        sdr.close()
    assert got.unmatched([("sim", None, "Simulated")]) == ["[[radio]] #2"]


@pytest.mark.parametrize("bad", [{"ppm": "1"}, {"ppm_accuracy": 1}, {"bias_t": 1}, {"tx": 0}, {"max_input_dbm": "1"},
                                 {"level": [{"freq": 1e9}]}, {"settings": []},
                                 {"rx_antenna": 3}, {"chain": [{"gain_db": "3"}]}])
def test_a_wrong_value_is_said(bad):
    with pytest.raises(ValueError):
        frontends.parse({"radio": [{"driver": "sim", **bad}]})


def test_check_command(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(pysdrlib.devices, "find", lambda: [pysdrlib.DeviceInfo("hackrf", "HackRF One", "abc")])
    path = tmp_path / "f.json"
    path.write_text(json.dumps(FILE))
    cli.main(["frontends", "check", str(path)])
    out = capsys.readouterr().out
    assert "hackrf@abc" in out and "no radio attached here" in out
    path.write_text('{"radios": []}')
    with pytest.raises(SystemExit) as done:
        cli.main(["frontends", "check", str(path)])
    assert done.value.code == 1


def test_a_server_sets_up_what_it_opens(tmp_path):
    from pysdrlib.remote import Server
    path = tmp_path / "f.json"
    path.write_text(json.dumps(FILE))
    server = Server("tcp://127.0.0.1:*", frontends=str(path)).start()
    try:
        server.open_device("sim", kwargs={"transmit": True})
        with pysdrlib.open(f"{server.endpoint}/sim-0", claim=True) as sdr:
            assert sdr.caps.station["location"] == "roof" and sdr.caps.channels["tx"] == 0
            with pytest.raises(err.NotSupported):
                sdr.start_tx()
            sdr.disable_tx(False)           # a client's own: the server's radio stays as its file says
            with pytest.raises(err.NotSupported):
                sdr.start_tx()
        assert [w.endswith("f.json: [[radio]] #2") for w in server.unmatched_frontends()] == [True]
    finally:
        server.stop()


# ---- when a calibration was measured, and how warm the radio was ----

def test_a_level_calibration_says_when_and_at_what_temperature(sim):
    sim.initialize(freq=100e6, rate=1e6)
    got = sim.set_level_calibration(-40.0, accuracy=0.5, date="2026-12-01T09:30:00Z", temperature=31.5)
    assert got["date"] == "2026-12-01T09:30:00Z" and got["temperature"] == 31.5 and got["holds"]
    assert sim.get_level_calibration()["date"] == "2026-12-01T09:30:00Z"


def test_a_calibration_made_now_has_todays_date_and_the_sensors_temperature(sim, monkeypatch):
    import datetime
    sim.initialize(freq=100e6, rate=1e6)
    got = sim.set_level_calibration(-40.0)
    made = datetime.datetime.fromisoformat(got["date"].replace("Z", "+00:00"))
    assert abs((datetime.datetime.now(datetime.timezone.utc) - made).total_seconds()) < 5
    assert got["temperature"] is None                                   # (a simulated radio has no thermometer)
    monkeypatch.setattr(type(sim), "sensors", lambda self, channel=0: {"temperature": 44.25})
    sim.caps.sensors = ("temperature",)
    assert sim.set_level_calibration(-40.0)["temperature"] == 44.25     # (the radio's chip, when it reports it)
    assert sim.set_level_calibration(-40.0, temperature=20.0)["temperature"] == 20.0


@pytest.mark.parametrize("date", ["yesterday", "2026-13-01", 20261201, ""])
def test_a_date_is_iso(sim, date):
    sim.initialize(freq=100e6, rate=1e6)
    with pytest.raises(ValueError):
        sim.set_level_calibration(-40.0, date=date)


def test_a_date_may_be_a_datetime(sim):
    import datetime
    sim.initialize(freq=100e6, rate=1e6)
    when = datetime.datetime(2026, 12, 1, 9, 30)
    assert sim.set_level_calibration(-40.0, date=when)["date"] == "2026-12-01T09:30:00"
    for bad in ("hot", float("nan"), True):
        with pytest.raises(ValueError):
            sim.set_level_calibration(-40.0, temperature=bad)


def test_a_level_table_point_carries_them_too(sim):
    sim.initialize(freq=433e6, rate=2e6)
    gain = sim.get_rx_gains_db()
    sim.set_level_table([{"freq": 433e6, "span": 20e6, "gain_db": dict(gain), "offset_db": -52.5, "accuracy": 1,
                          "date": "2026-12-01", "temperature": 30.0}])
    got = sim.get_level_calibration()
    assert got["date"] == "2026-12-01" and got["temperature"] == 30.0 and got["offset_db"] == -52.5
    sim.set_level_table([{"freq": 433e6, "span": 20e6, "gain_db": dict(gain), "offset_db": -52.5}])
    assert sim.get_level_calibration()["date"] is None and sim.get_level_calibration()["temperature"] is None
    with pytest.raises(ValueError):
        sim.set_level_table([{"freq": 433e6, "span": 20e6, "gain_db": 10, "offset_db": 0, "date": "later"}])
