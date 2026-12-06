"""Family names ("uhd" for b210, x310 and x410) and `pysdrlib ls`: UHD over a fake driver, no hardware."""
from types import SimpleNamespace

import pytest

import pysdrlib
from pysdrlib import cli, devices, err, options, testing

pytest.importorskip("pysdrlib.uhd", exc_type=ImportError)

from devices import UHD_FAKE, FakeDevice
from pysdrlib import uhd as uhd_package
from pysdrlib.uhd import uhd as uhd_module
from pysdrlib.uhd import images
from pysdrlib.uhd import lib as real_lib

B200 = {"type": "b200", "name": "B210", "serial": "31B92DD", "product": "B210"}
X300 = {"type": "x300", "addr": "192.168.10.2", "serial": "3125A1F", "product": "X310"}
FAMILY = ("b210", "x310", "x410")


@pytest.fixture
def bus(monkeypatch):
    """libuhd over fakes: bus.answers[query] is what UHD finds; bus.asked and bus.opened what it was asked"""
    bus = SimpleNamespace(answers={}, asked=[], opened=[])

    def find(args=""):
        bus.asked.append(args)
        return bus.answers.get(args, [])

    def open_(args=""):
        bus.opened.append(args)
        serial = dict(p.split("=", 1) for p in args.split(",") if "=" in p).get("serial", "31B92DD")
        fake = {**UHD_FAKE, "info": lambda: {"mboard_serial": serial}, "set_tx_rate": lambda r, c=0: r,
                "get_tx_rate": lambda c=0: 10e6, "rx_freq_range": lambda c=0: (10e6, 6e9),
                "tx_freq_range": lambda c=0: (10e6, 6e9), "rx_gain_range": lambda c=0: (0, 31.5, 0.5),
                "tx_gain_range": lambda c=0: (0, 31.5, 0.5)}
        return FakeDevice(fake, uhd_module.B210.SAMPLE_FORMAT)

    native = SimpleNamespace(find=find, open=open_, init=lambda: None)
    import pysdrlib.uhd.lib as lib_module
    monkeypatch.setattr(lib_module, "uhd", native)
    monkeypatch.setattr(uhd_module, "lib", SimpleNamespace(uhd=native, err=real_lib.err))
    monkeypatch.setattr(uhd_module._XSeries, "_warned", True)
    monkeypatch.setattr(images, "prepare", lambda lib, args: "/images")
    monkeypatch.setattr(images, "prepare_find", lambda: False)
    monkeypatch.setattr(images, "prepare_family", lambda: None)
    monkeypatch.setattr(devices, "_library_ready", lambda name, build: (devices.family_of(name) or name) == "uhd")
    return bus


class TestNames:
    def test_the_family_and_its_drivers(self):
        assert devices.families()["uhd"] == FAMILY
        assert set(FAMILY) <= set(devices.ls()) and "uhd" not in devices.ls() and "uhd" in devices.packages()
        assert devices.members("uhd") == FAMILY and devices.members("x310") == ("x310",)
        assert devices.family_of("b210") == "uhd" and devices.family_of("sim") is None
        assert devices.accepts("uhd", ["sim", "x410"]) and not devices.accepts("b210", ["x410"])

    def test_a_listing_shows_the_family_once(self):
        assert devices.describe_drivers(["x310", "sim", "b210", "x410", "hackrf"]) == "hackrf, sim, uhd (b210, x310, x410)"
        assert devices.describe_drivers(["x310"]) == "uhd (x310)" and devices.describe_drivers([]) == "(none)"
        with pytest.raises(err.NoDevice, match=r"uhd \(b210, x310, x410\)"):
            devices.get("nothing")

    def test_the_family_package_conforms(self):
        for name in ("uhd", "b210"):
            assert not testing.errors(testing.check_package(name))


class TestOpen:
    def test_a_b2xx_on_usb_opens_as_one_and_no_network_is_probed(self, bus):
        bus.answers["type=b200"] = [B200]
        with pysdrlib.open("uhd") as sdr:
            assert type(sdr) is uhd_module.B210
        assert set(bus.asked) == {"type=b200"} and bus.opened == ["type=b200,serial=31B92DD"]

    def test_an_address_is_asked_and_its_radio_opened(self, bus):
        bus.answers.update({"type=b200": [B200], "addr=192.168.10.2": [X300]})
        with pysdrlib.open("uhd", addr="192.168.10.2") as sdr:
            assert type(sdr) is uhd_module.X310
        assert bus.opened == ["serial=3125A1F,addr=192.168.10.2"]

    def test_an_address_in_the_device_string_too(self, bus):
        bus.answers["addr=192.168.10.2"] = [X300]
        with pysdrlib.open("uhd", args="addr=192.168.10.2") as sdr:
            assert type(sdr) is uhd_module.X310

    def test_by_serial_and_target(self, bus):
        bus.answers["type=b200"] = [{**B200, "serial": "AAA111"}, B200]
        with pysdrlib.open("uhd@92dd") as sdr:
            assert sdr.caps.info["serial"] == "31B92DD"
        with pytest.raises(err.NoDevice, match="ZZZ"):
            pysdrlib.open("uhd", serial="ZZZ")

    def test_the_command_line_options(self, bus):
        bus.answers["addr=192.168.10.2"] = [X300]
        args = SimpleNamespace(device="uhd", serial=None, label=None, init=[], arg=["addr=192.168.10.2"])
        with options.open_device(args, "uhd") as sdr:
            assert type(sdr) is uhd_module.X310

    def test_find_lists_every_members_units_under_their_own_names(self, bus):
        bus.answers.update({"type=b200": [B200], "addr=192.168.10.2": [X300]})
        assert [i.driver for i in pysdrlib.find("uhd", addresses="192.168.10.2")] == ["b210", "x310"]
        assert [i.driver for i in pysdrlib.find("b210", addresses="192.168.10.2")] == ["b210"]

    def test_device_and_capabilities_are_the_attached_units(self, bus):
        bus.answers["type=b200"] = [B200]
        assert type(pysdrlib.device("uhd")) is uhd_module.B210
        assert pysdrlib.capabilities("uhd").freq == uhd_module.B210().caps.freq

    @pytest.mark.parametrize("call", [pysdrlib.device, pysdrlib.capabilities, pysdrlib.open])
    def test_with_nothing_attached_the_models_are_named(self, bus, call):
        with pytest.raises(err.NoDevice, match="b210, x310, x410"):
            call("uhd")
        assert set(bus.asked) == {"type=b200"}


class TestServer:
    @pytest.fixture
    def server(self, bus):
        pytest.importorskip("zmq")
        from pysdrlib.remote import Server
        bus.answers["type=b200"] = [B200]
        with Server("tcp://127.0.0.1:0", devices=["uhd"], lease=0) as server:
            yield server

    def test_a_family_in_devices_is_all_its_drivers(self, server):
        assert tuple(server.types()) == FAMILY

    @pytest.mark.parametrize("request_", [{}, {"need": {"freq": 100e6}}])
    def test_a_client_opens_the_family_and_gets_the_model(self, server, request_):
        from pysdrlib.remote import Client
        with pysdrlib.open(f"{server.endpoint}/uhd", **request_) as dev:
            assert dev.id == "b210-0" and dev.type == "b210"
        with Client(server.endpoint) as c:
            assert c.caps("uhd").freq == uhd_module.B210().caps.freq

    def test_by_address(self, server, bus):
        from pysdrlib.remote import RemoteDevice
        bus.answers["addr=192.168.10.2"] = [X300]
        with RemoteDevice(server.endpoint, "uhd") as dev:
            assert dev.type == "b210"
        dev = RemoteDevice(server.endpoint, "uhd")
        dev.open(addr="192.168.10.2")
        with dev:
            assert dev.id == "x310-0"

    def test_with_nothing_attached(self, server, bus):
        bus.answers.clear()
        with pytest.raises(err.NoDevice, match="b210, x310, x410"):
            pysdrlib.open(f"{server.endpoint}/uhd")

    def test_a_client_may_pass_no_more_than_to_a_member(self, server, bus):
        assert server.client_args("uhd") == server.client_args("b210")
        bus.asked.clear()
        for kwargs in ({"args": "addr=1.2.3.4"}, {"addr": "1.2.3.4,fpga=x"}):
            with pytest.raises(err.InvalidValue):
                server.open_device("uhd", kwargs=kwargs, client=True)
        assert not bus.asked   # refused before anything is looked for

    def test_the_operators_allowance_for_a_family(self):
        pytest.importorskip("zmq")
        from pysdrlib.remote import Server
        server = Server("tcp://127.0.0.1:0", client_args={"uhd": ["args"]})
        try:
            assert all("args" in server.client_args(name)["open"] for name in ("uhd", *FAMILY))
            assert "args" not in server.client_args("hackrf")["open"]
        finally:
            server.stop()

    def test_a_frontends_entry_may_name_the_family(self):
        from pysdrlib.remote import frontends
        said = frontends.parse({"radio": [{"driver": "uhd", "chain": [{"port": "RX2"}]}]})
        assert said.chains_for("b210") and said.chains_for("x410") and not said.chains_for("hackrf")
        only = frontends.parse({"radio": [{"driver": "x310", "chain": [{"port": "RX2"}]}]})
        assert only.chains_for("x310") and not only.chains_for("b210")


class TestLs:
    def run(self, capsys):
        with pytest.raises(SystemExit) as exit_:
            cli.main(["ls"])
        assert not exit_.value.code
        return capsys.readouterr()

    def test_a_table_of_the_radios_and_the_drivers(self, bus, capsys):
        bus.answers["type=b200"] = [B200]
        lines = self.run(capsys).out.splitlines()
        assert lines[0].split() == ["DRIVER", "SERIAL", "RADIO"]
        assert lines[1].split() == ["b210", "31B92DD", "UHD", "B210", "31B92DD"]
        assert lines[-1].startswith("drivers: ") and "uhd (b210, x310, x410)" in lines[-1]
        assert bus.asked == ["type=b200"] and not bus.opened

    def test_nothing_attached_and_libraries_missing(self, bus, capsys):
        out = self.run(capsys)
        assert out.out.startswith("no radios found\n") and "pysdrlib build" in out.out and "Traceback" not in out.err
        assert "hackrf" in devices.unbuilt() and "uhd" not in devices.unbuilt()

    def test_client_list_shows_the_same_table(self, bus, capsys):
        pytest.importorskip("zmq")
        from pysdrlib.remote import Server
        bus.answers["type=b200"] = [B200]
        with Server("tcp://127.0.0.1:0", devices=["uhd"], lease=0) as server:
            server.scan()
            cli.main(["client", server.endpoint, "list"])
        out = capsys.readouterr().out
        assert "attached, not open:\n  DRIVER  SERIAL   RADIO\n  b210    31B92DD  UHD B210 31B92DD\n" in out
        assert out.rstrip().endswith("drivers: uhd (b210, x310, x410)")
