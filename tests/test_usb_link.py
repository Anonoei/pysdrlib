"""The USB link a radio is on (pysdrlib.base.usb): its speed from sysfs, what it carries, the warning past it"""
import warnings

import pytest

import pysdrlib
from pysdrlib import warn
from pysdrlib.base import usb
from pysdrlib.sim.sim import Sim

RTL = (("RTL-SDR", "0bda", "2838|2832"),)


def device(root, name, vendor, product, speed, serial=None):
    d = root / name
    d.mkdir()
    (d / "idVendor").write_text(vendor + "\n")
    (d / "idProduct").write_text(product + "\n")
    (d / "speed").write_text(f"{speed}\n")
    if serial:
        (d / "serial").write_text(serial + "\n")


def test_the_speed_is_the_units_by_its_ids_and_serial(tmp_path):
    device(tmp_path, "1-5.4", "0bda", "2838", 480, "V4000001")
    device(tmp_path, "1-3", "048d", "5702", 12)
    (tmp_path / "usb1").mkdir()   # (no IDs: a bus, left out)
    assert usb.link_speed(RTL, root=tmp_path) == 480
    assert usb.link_speed(RTL, "v4000001", root=tmp_path) == 480
    assert usb.link_speed((("HackRF", "1d50", "6089"),), root=tmp_path) is None
    device(tmp_path, "3-1", "0bda", "2832", 12, "00000002")
    assert usb.link_speed(RTL, root=tmp_path) is None   # two, and no serial to tell them apart
    assert usb.link_speed(RTL, "00000002", root=tmp_path) == 12
    assert usb.link_speed(RTL, root=tmp_path / "nowhere") is None   # (not Linux)


def test_what_a_link_carries():
    assert usb.carries(480) == 40e6 and usb.carries(5000) == 380e6 and usb.carries(1) == 0
    assert usb.name(480) == "high" and usb.name(5000) == "super"


class OnUSB(Sim):
    """A sim on a USB link: two bytes a sample (8-bit I/Q)"""
    USB_IDS = RTL
    USB_BYTES = 2


def test_a_rate_the_link_cant_carry_is_warned_of_once(tmp_path, monkeypatch):
    device(tmp_path, "1-1", "0bda", "2838", 12)   # full speed: about 1 MB/s, 0.5 MS/s of 8-bit I/Q
    monkeypatch.setattr(usb, "ROOT", tmp_path)
    sdr = OnUSB(realtime=False)
    sdr.open()
    try:
        assert sdr.caps.info["usb_speed"] == "full" and float(sdr.caps.info["usb_max_rate"]) == 0.5e6
        with pytest.warns(warn._Warning, match=r"USB full link \(12 Mbit/s\).*0\.5 MS/s"):
            sdr.set_rx_sample_rate(1e6)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            sdr.set_rx_sample_rate(1e6)     # (said once)
            sdr.set_rx_sample_rate(0.25e6)  # within it
    finally:
        sdr.close()


def test_a_fast_link_and_an_unknown_one_say_nothing(tmp_path, monkeypatch):
    device(tmp_path, "1-1", "0bda", "2838", 480)
    monkeypatch.setattr(usb, "ROOT", tmp_path)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pysdrlib.device("sim", realtime=False) as sdr:   # (no USB IDs)
            sdr.open()
            sdr.set_rx_sample_rate(20e6)
            assert "usb_speed" not in sdr.caps.info
        sdr = OnUSB(realtime=False)
        sdr.open()
        try:
            sdr.set_rx_sample_rate(3.2e6)
            assert sdr.caps.info["usb_speed"] == "high"
        finally:
            sdr.close()


def test_the_rx888_carries_its_adc_whatever_the_rate():
    RX888 = pytest.importorskip("pysdrlib.extio", exc_type=ImportError).RX888   # (its extension built)
    rx = RX888.__new__(RX888)
    assert rx._usb_most(480, 1) == 0 and rx._usb_most(5000, 1) == RX888.CAPS.rates[0].hi


def test_network_usrps_have_no_usb_ids():
    pytest.importorskip("pysdrlib.uhd", exc_type=ImportError)   # (its library built, or none to load)
    from pysdrlib.uhd.uhd import B210, X310
    assert usb.ids_of(X310) == () and usb.ids_of(B210)
