"""Sensors under the same names on every radio (ref_locked, lo_locked, temperature, clock_source), and the clock source in use"""
import pytest

from pysdrlib.base import sensors as _sensors


@pytest.mark.parametrize("reading, flag", [(True, True), (False, False), ("true", True), ("false", False), ("locked", True),
                                           ("unlocked", False), ("True", True), (" 1 ", True), (0, False), ("", None),
                                           ("n/a", None), (None, None)])
def test_a_reading_is_locked_or_not(reading, flag):
    assert _sensors.flag(reading) is flag


@pytest.mark.parametrize("reading, degrees", [(41.5, 41.5), ("47.5", 47.5), ("47.5 C", 47.5), ("212 F", 100.0),
                                              ("300 K", pytest.approx(26.85)), (True, None), ("warm", None), ("", None)])
def test_a_temperature_is_in_celsius(reading, degrees):
    assert _sensors.celsius(reading) == degrees


def test_first_takes_the_first_it_has():
    assert _sensors.first({"b": 2, "c": 3}, ("a", "b", "c")) == 2 and _sensors.first({}, ("a",)) is None


def test_the_clock_source_is_what_the_hardware_says(sdr, spec):
    if spec.driver not in ("b210", "bladerf"):
        assert sdr.get_clock_source() is None
        assert "clock_source" not in sdr.sensors()
        return
    name = "gpsdo" if spec.driver == "b210" else "external"
    call = "get_clock_source" if spec.driver == "b210" else "get_clock_select"
    sdr.device._returns[call] = lambda: name
    assert sdr.get_clock_source() == name                   # (what it says, not what was set: nothing was)
    assert sdr.sensors()["clock_source"] == name


def test_the_standard_sensors_of_a_usrp(make_sdr, spec):
    if spec.driver != "b210":
        return
    sdr = make_sdr()
    sdr.open()
    sdr.device._returns["mboard_sensors"] = lambda: {"ref_locked": "false"}
    sdr.device._returns["rx_sensors"] = lambda c=0: {"lo_locked": "true locked", "temp": "52.25 C", "rssi": "-80.0 dB"}
    sdr.device._returns["tx_sensors"] = lambda c=0: {"lo_locked": "false"}
    found = sdr.sensors()
    assert found["ref_locked"] is False and found["lo_locked"] is True and found["temperature"] == 52.25
    assert found["mboard.ref_locked"] == "false" and found["rx.rssi"] == "-80.0 dB"      # (the radio's own stay)
    sdr.initialize(freq=100e6, rate=1e6)
    sdr.start_tx()
    assert sdr.sensors()["lo_locked"] is False             # (the transmitter's, while transmitting)
    sdr.stop_tx()
    assert sdr.sensors()["lo_locked"] is True


def test_a_usrp_names_only_what_it_reads(make_sdr, spec):
    if spec.driver != "b210":
        return
    sdr = make_sdr()
    sdr.open()
    assert set(sdr.caps.sensors) == {"clock_source"}        # (the fake's sensors are empty)
    assert set(sdr.sensors()) == {"clock_source"}


def test_the_standard_sensors_of_a_bladerf(sdr, spec):
    if spec.driver != "bladerf":
        return
    found = sdr.sensors()
    assert found["temperature"] == 41.5 and found["mboard.pll_locked"] is True
    assert "ref_locked" not in found and set(sdr.caps.sensors) == {"temperature", "clock_source"}


def test_the_sensors_cross_the_wire(sdr):
    from pysdrlib.base import caps as _caps
    assert _caps.from_json(sdr.caps.json()).sensors == tuple(sdr.caps.sensors)
