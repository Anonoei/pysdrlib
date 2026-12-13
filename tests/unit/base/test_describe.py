"""describe_status, describe_rx_antennas and Radio.describe_antennas: text for what a program shows"""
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
