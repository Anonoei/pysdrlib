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


@pytest.fixture
def resets(bus, monkeypatch):
    from pysdrlib.base import usb
    done = []
    monkeypatch.setattr(usb, "reset", done.append)
    monkeypatch.setattr(usb, "holders", lambda node: [])
    for name, serial, num in (("4-1", "31B92DD", 4), ("4-2", "2548102", 5)):
        unit(bus, name, "2500", "0020", serial)
        (bus / name / "busnum").write_text("4\n")
        (bus / name / "devnum").write_text(f"{num}\n")
    return done


def test_reset_one_by_serial_or_port(bus, resets):
    from pysdrlib import err
    assert devices.reset_usb("b210@31b92dd", root=bus)["path"] == "4-1"
    assert devices.reset_usb("4-2", root=bus)["serial"] == "2548102"
    assert devices.reset_usb("uhd@2548102", root=bus)["driver"] == "b210"   # (by its family's name)
    assert resets == ["/dev/bus/usb/004/004", "/dev/bus/usb/004/005", "/dev/bus/usb/004/005"]
    with pytest.raises(err.NoDevice, match="several"):
        devices.reset_usb("b210", root=bus)
    with pytest.raises(err.NoDevice, match="no radio"):
        devices.reset_usb("hackrf", root=bus)


def test_reset_refuses_one_a_program_has_open(bus, resets, monkeypatch):
    import os
    from pysdrlib import err
    from pysdrlib.base import usb
    monkeypatch.setattr(usb, "holders", lambda node: [os.getpid()])
    with pytest.raises(err.Busy, match="this program"):
        devices.reset_usb("b210@31B92DD", force=True, root=bus)
    monkeypatch.setattr(usb, "holders", lambda node: [1234])
    with pytest.raises(err.Busy, match="pid 1234"):
        devices.reset_usb("b210@31B92DD", root=bus)
    devices.reset_usb("b210@31B92DD", force=True, root=bus)
    assert resets == ["/dev/bus/usb/004/004"]


def test_a_stuck_radio_names_the_reset(bus):
    unit(bus, "4-1", "2500", "0020", "31B92DD")
    (silent,) = devices.unanswered([], root=bus)
    assert "pysdrlib reset b210@31B92DD" in silent["reason"]


def test_a_radio_a_program_holds_names_it(bus, monkeypatch):
    from pysdrlib.base import usb
    unit(bus, "4-1", "2500", "0020", "31B92DD")
    (bus / "4-1" / "busnum").write_text("4\n")
    (bus / "4-1" / "devnum").write_text("4\n")
    monkeypatch.setattr(usb, "holders", lambda node: [4242])
    monkeypatch.setattr(usb, "program", lambda pid: f"pyspecan (pid {pid})")
    (silent,) = devices.unanswered([], root=bus)
    assert silent["reason"] == "open in pyspecan (pid 4242)"


def test_the_program_of_a_process():
    import os
    from pysdrlib.base import usb
    assert f"(pid {os.getpid()})" in usb.program(os.getpid()) and usb.program(0) == "pid 0"
