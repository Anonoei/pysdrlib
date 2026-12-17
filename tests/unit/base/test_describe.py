"""describe_status, describe_rx_antennas and Radio.describe_antennas: text for what a program shows"""
import pytest

import pysdrlib
from pysdrlib.base.antennas import describe_port
from pysdrlib.targets import Radio


def test_a_port_is_a_line():
    assert describe_port("RX2", {"name": "ANT500", "kind_name": "Whip / monopole", "impedance": 50.0}, selected=True) \
        == "RX2: ANT500 (Whip / monopole, 50 ohm) (in use)"
    assert describe_port("TX/RX", name="a loop", inverted=True) == "TX/RX: a loop (mirrored)"
    assert describe_port(None) == "" and describe_port("B") == "B:"


def test_the_status_is_one_line_and_leaves_out_what_has_no_meaning():
    with pysdrlib.open("sim", realtime=False) as sdr:
        assert sdr.describe_status({"clock_source": "external", "ref_locked": False, "lo_locked": True, "temperature": 41.6,
                                    "tx_calibrated": 100e6}) == "clock external · reference NOT LOCKED · LO locked · 42 °C · transmitter calibrated at 100 MHz"
        assert sdr.describe_status({"clock_source": "internal", "ref_locked": True}) == "clock internal"
        assert sdr.describe_status({}) == "" and isinstance(sdr.describe_status(), str)


def test_the_antennas_are_lines():
    with pysdrlib.open("sim", realtime=False) as sdr:
        sdr.caps.antennas = {"rx": ["A", "B"], "tx": []}
        sdr._set_antenna = lambda *a, **k: None
        sdr.set_rx_antenna("B")
        assert sdr.describe_rx_antennas() == ["A:", "B: (in use)"]
    radio = Radio("x", "host/sim-0", "hosted", "sim", server="host", antennas=({"port": "RX2", "name": "whip", "antenna": None},))
    assert radio.describe_antennas() == ["RX2: whip"]


def test_a_radio_says_what_it_can_do_apart_from_what_the_library_has():
    import pytest

    from pysdrlib.base._device_info import _CAN
    with pysdrlib.open("sim", realtime=False) as sdr:
        found = sdr.abilities()
        assert set(found) == set(_CAN) and all(isinstance(v, bool) for v in found.values())
        assert found["rx"] and found["retune"] and sdr.can("tx") == bool(sdr.caps.channels.get("tx"))
        with pytest.raises(ValueError, match="one of"):
            sdr.can("fly")


def test_a_dotted_name_is_a_server_unless_it_names_a_file():
    from pysdrlib import targets
    assert targets.is_server_address("radiohost.lan") and targets.is_server_address("10.0.0.5")
    assert not targets.is_server_address("capture.sigmf") and not targets.is_server_address("rec.cf32")
    assert not targets.is_server_address("b210")
    with pytest.raises(pysdrlib.err.NoDevice, match="is a server"):
        pysdrlib.open("radiohost.lan")
