"""Radios on the USB bus that no driver answered for (`devices.unanswered`), and how `list` and `ls` show them"""
import pytest

from pysdrlib import devices
from pysdrlib.devices import DeviceInfo
from pysdrlib.remote.cli import list_rows


def unit(root, name, vendor, product, serial=None):
    d = root / name
    d.mkdir()
    (d / "idVendor").write_text(vendor + "\n")
    (d / "idProduct").write_text(product + "\n")
    (d / "speed").write_text("480\n")
    if serial:
        (d / "serial").write_text(serial + "\n")


@pytest.fixture
def bus(tmp_path, monkeypatch):
    monkeypatch.setattr(devices, "unbuilt", lambda: [])
    return tmp_path


def b210(serial):
    return DeviceInfo(driver="b210", label=f"UHD B210 {serial}", serial=serial, index=0)


def test_a_unit_no_driver_listed_is_unanswered(bus):
    unit(bus, "4-1", "2500", "0020", "31B92DD")
    unit(bus, "4-2", "2500", "0020", "2548102")
    silent = devices.unanswered([b210("2548102")], root=bus)
    assert [(u["driver"], u["serial"], u["path"]) for u in silent] == [("b210", "31B92DD", "4-1")]
    assert "another program, or stuck" in silent[0]["reason"]


def test_one_open_here_is_not(bus):
    unit(bus, "4-1", "2500", "0020", "31B92DD")
    assert devices.unanswered([], held=["31b92dd"], root=bus) == []


def test_a_unit_listed_without_a_serial_accounts_for_one(bus):
    unit(bus, "6-1", "04b4", "00f1")
    assert devices.unanswered([DeviceInfo(driver="extio", label="RX-888", serial=None, index=0)], root=bus) == []
    assert [u["driver"] for u in devices.unanswered([], root=bus)] == ["extio"]


def test_a_driver_without_its_library_says_so(bus, monkeypatch):
    monkeypatch.setattr(devices, "unbuilt", lambda: ["rtl_sdr"])
    unit(bus, "1-5", "0bda", "2838", "V4000001")
    (silent,) = devices.unanswered([], root=bus)
    assert "pysdrlib build rtl_sdr" in silent["reason"]


def test_list_is_one_table_of_radios():
    res = {"devices": [{"id": "b210-0", "type": "b210", "name": "B210", "serial": "2548102", "description": "",
                        "freq": 100e6, "rate": 2e6, "wire": "ci16", "controlled": True, "program": "pyspecan",
                        "client": "10.0.1.2", "state": {"open": True, "rx": True}, "chains": []}],
           "available": [{"driver": "b210", "label": "UHD B210 2548102", "serial": "2548102", "hosted": "b210-0", "description": ""},
                         {"driver": "rtl_sdr", "label": "Generic RTL2832U OEM", "serial": "V4000001", "hosted": None,
                          "description": "RTL-SDR Blog V4"}],
           "unanswered": [{"driver": "b210", "serial": "31B92DD", "path": "4-1", "what": "Ettus USRP B2xx",
                           "reason": "not answering", "description": ""}]}
    header, rows, _ = list_rows(res)
    assert header == ("ID", "DRIVER", "SERIAL", "RADIO", "STATE")
    assert rows[0][:4] == ("b210-0", "b210", "2548102", "UHD B210") and "pyspecan" in rows[0][4] and "100 MHz" in rows[0][4]
    assert rows[1] == ("-", "rtl_sdr", "V4000001", "RTL-SDR Blog V4", "free")
    assert rows[2] == ("-", "b210", "31B92DD", "Ettus USRP B2xx", "on USB 4-1, not answering")
    assert list_rows({"devices": [], "available": []})[1] == []   # (an older server: no "unanswered")
