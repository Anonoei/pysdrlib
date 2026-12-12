"""UHD (B210)'s own Python behaviour over a fake driver. What every device does is in test_device_contract.py."""
import time

import numpy as np
import pytest

from support.devices import BY_NAME, UHD_FAKE, FakeDevice, fake_lib

pytest.importorskip("pysdrlib.uhd", exc_type=ImportError)

from pysdrlib import units
from pysdrlib import err
from pysdrlib.uhd import images
from pysdrlib.uhd import B210

config = B210.CAPS
from pysdrlib.uhd.lib import err as lib_err


@pytest.fixture
def spec():
    return BY_NAME["uhd"]


def calls(sdr, name):
    return sdr.device.of(name)


def test_open_by_serial_goes_into_the_device_address(make_sdr, monkeypatch):
    sdr = make_sdr()
    opened = []
    fake = sdr.__class__.__module__
    import sys
    native = sys.modules[fake].lib.uhd
    monkeypatch.setattr(native, "open", lambda args="": opened.append(args) or FakeDevice(UHD_FAKE))
    sdr.open(serial="31B92DD", args="type=b200")
    assert opened == ["serial=31B92DD,type=b200"]


def test_the_transport_settings_go_into_the_device_address(make_sdr, monkeypatch):
    from pysdrlib.uhd import settings
    import sys
    sdr = make_sdr()
    opened = []
    native = sys.modules[sdr.__class__.__module__].lib.uhd
    monkeypatch.setattr(native, "open", lambda args="": opened.append(args) or FakeDevice(UHD_FAKE))
    monkeypatch.setattr(settings.transport, "RECV_FRAME_SIZE", 8192)
    monkeypatch.setattr(settings.transport, "NUM_RECV_FRAMES", 64)
    sdr.open(serial="31B92DD", args="type=b200,num_recv_frames=8")
    assert opened == ["serial=31B92DD,type=b200,num_recv_frames=8,recv_frame_size=8192"]   # (what the arguments say stays)


def test_a_server_matches_a_frontends_serial_when_opened_by_type(make_sdr):
    """No scan picked the unit, so the serial is what the opened radio says"""
    pytest.importorskip("zmq")
    from pysdrlib.base.caps import Chain
    from pysdrlib.remote import Server, frontends
    make_sdr()   # the driver over its fake, for the server too
    lnb = Chain(lo=9.75e9, name="lnb")
    fitted = frontends.Frontends([({"serial": "ABC123"}, [lnb])])
    with Server("tcp://127.0.0.1:0", devices=["b210"], lease=0, frontends=fitted) as server:
        worker, _ = server.open_device("b210")
        assert worker.device.caps.chains == [lnb]
        assert worker.serial() == "ABC123"


def test_no_device_is_NoDevice(make_sdr):
    sdr = make_sdr(open_error=lib_err.NOT_FOUND("none"))
    with pytest.raises(err.NoDevice):
        sdr.open()


class TestGain:
    """One stage per direction: the AD9361's PGA"""

    def test_stages(self, sdr):
        assert set(sdr.caps.gains["rx"]) == {"PGA"} and set(sdr.caps.gains["tx"]) == {"PGA"}

    def test_rx_pga_reaches_the_driver(self, sdr):
        assert sdr.set_rx_pga_gain(42) == 42
        assert calls(sdr, "set_rx_gain")[-1] == (42.0, 0)

    def test_tx_pga_has_quarter_db_steps(self, sdr):
        assert sdr.set_tx_pga_gain(10.25) == 10.25
        assert calls(sdr, "set_tx_gain")[-1] == (10.25, 0)

    def test_rx_gain_is_clamped(self, sdr):
        with pytest.warns(Warning):
            assert sdr.set_rx_pga_gain(500) == config.stage("rx", "PGA").max

    def test_generic_gain_is_the_pga(self, sdr):
        sdr.set_rx_gain(units.dB(30))
        sdr.set_tx_gain()
        assert calls(sdr, "set_rx_gain")[-1] == (30.0, 0)
        assert calls(sdr, "set_tx_gain")[-1] == (float(config.stage("tx", "PGA").default), 0)

    def test_agc_is_a_receive_gain_mode(self, sdr):
        assert sdr.rx_gain_modes() == ["manual", "agc", "track", "track-clip"] and sdr.tx_gain_modes() == ["manual"]
        sdr.set_rx_gain_mode("agc")
        sdr.set_rx_gain_mode("manual")
        assert calls(sdr, "set_rx_agc") == [(True, 0), (False, 0)]


class TestControls:
    def test_antenna(self, sdr):
        assert sdr.rx_antennas() == ["TX/RX", "RX2"] and sdr.tx_antennas() == ["TX/RX"]
        sdr.set_rx_antenna("RX2")
        assert calls(sdr, "set_rx_antenna") == [("RX2", 0)]
        with pytest.raises(err.NotSupported):
            sdr.set_tx_antenna("RX2")

    def test_bandwidth_goes_to_the_requested_direction(self, sdr):
        sdr.set_rx_bandwidth(8e6)
        sdr.set_tx_bandwidth(4e6)
        assert calls(sdr, "set_rx_bandwidth")[-1] == (8e6, 0) and calls(sdr, "set_tx_bandwidth")[-1] == (4e6, 0)

    def test_clock_source(self, sdr):
        assert sdr.clock_sources() == ["internal", "external", "gpsdo"]
        sdr.set_clock_source("external")
        assert calls(sdr, "set_clock_source") == [("external",)]

    def test_no_bias_tee(self, sdr):
        assert "bias_t" not in sdr.settings()
        with pytest.raises(err.NotSupported):
            sdr.set_bias_t(True)

    def test_settings(self, sdr):
        assert {"dc_offset_auto", "iq_balance_auto", "time_source", "master_clock_rate"} <= set(sdr.settings())
        sdr.set_setting("dc_offset_auto", False)
        sdr.set_setting("iq_balance_auto", True)
        sdr.set_setting("time_source", "external")
        assert calls(sdr, "set_rx_dc_offset") == [(False, 0)] and calls(sdr, "set_rx_iq_balance") == [(True, 0)]
        assert calls(sdr, "set_time_source") == [("external",)]
        with pytest.raises(err.InvalidValue):
            sdr.set_setting("time_source", "wwv")

    def test_caps_info_and_channels(self, sdr):
        assert sdr.caps.info["mboard_serial"] == "ABC123"
        assert sdr.caps.info["serial"] == "ABC123"   # the name every driver gives it (UHD's own is mboard_serial)
        assert sdr.get_rx_context().hw == "UHD B210 ABC123"
        assert sdr.caps.channels == {"rx": 2, "tx": 2}   # frontends A and B, each way
        assert sdr.caps.shared["freq"] == "direction"    # one synthesizer per direction


class TestMasterClock:
    """UHD's own choice fails or gives odd decimations; the driver picks an even multiple of the rate"""

    @pytest.mark.parametrize("rate, mcr", [(10e6, 40e6), (1e6, 32e6), (2.4e6, 38.4e6), (30.72e6, 30.72e6), (61.44e6, 61.44e6),
                                           (25e6, 25e6), (200e3, 25.6e6)])
    def test_choice(self, sdr, rate, mcr):
        sdr.device._returns["get_master_clock_rate"] = lambda: 7e6     # nothing suitable running
        assert sdr._master_clock_for(rate) == pytest.approx(mcr)

    @pytest.mark.parametrize("rate, mcr", [(10e6, 20e6), (2e6, 16e6), (1e6, 16e6), (30.72e6, 30.72e6), (15.36e6, 30.72e6)])
    def test_two_channels_keep_the_clock_under_30_72_mhz(self, sdr, rate, mcr):
        sdr.device._returns["get_master_clock_rate"] = lambda: 40e6
        assert sdr._master_clock_for(rate, channels=2) == pytest.approx(mcr)

    def test_keeps_a_running_clock_that_fits(self, sdr):
        sdr.device._returns["get_master_clock_rate"] = lambda: 40e6
        assert sdr._master_clock_for(10e6) == 40e6 and sdr._master_clock_for(40e6) == 40e6
        assert sdr._master_clock_for(8e6) == 32e6        # 40 MHz / 8 MHz is an odd decimation: not kept

    def test_changes_pause_streams(self, sdr):
        sdr.device._returns["get_master_clock_rate"] = lambda: 7e6
        sdr.device._returns["is_streaming"] = lambda: True
        sdr.device._returns["is_transmitting"] = lambda: True
        sdr.set_rx_sample_rate(10e6)
        names = sdr.device.names()
        i = names.index("set_master_clock_rate")
        streams = ("stop_tx", "pause_rx", "resume_rx", "start_tx")
        assert sorted(n for n in names[:i] if n in streams) == ["pause_rx", "stop_tx"]   # (neither runs across it)
        assert sorted(n for n in names[i:] if n in streams) == ["resume_rx", "start_tx"]

    def test_pinned_clock_is_left_alone(self, sdr):
        sdr.set_setting("master_clock_rate", 32e6)
        sdr.device.calls.clear()
        sdr.set_rx_sample_rate(10e6)
        assert "set_master_clock_rate" not in sdr.device.names()
        sdr.set_setting("master_clock_rate", 0)       # automatic again


class TestTransmit:
    def test_start_sizes_the_queue_for_the_rate(self, sdr):
        sdr.set_rx_sample_rate(10e6)
        sdr.start_tx()
        assert calls(sdr, "set_tx_buffer")[-1] == (int(type(sdr).TX_BUFFER_SECONDS * sdr.get_rx_sample_rate()),)
        assert sdr.device.names()[-1] == "start_tx"
        sdr.stop_tx()
        assert sdr.device.names()[-1] == "stop_tx"

    def test_write_needs_start_tx(self, sdr):
        with pytest.raises(err.NotStreaming):    # as read() does without start_rx()
            sdr.write(np.zeros(4, np.complex64))

    def test_write_hands_over_complex64_whatever_it_was_given(self, sdr):
        got = []
        sdr.device._returns["write_tx"] = lambda x, timeout, slot=0: got.append(x) or len(x)
        sdr.device._returns["tx_error"] = lambda: ""
        sdr.start_tx()
        assert sdr.write(np.ones(8, np.complex128)) == 8
        assert got[0].dtype == np.complex64 and got[0].flags.c_contiguous

    def test_write_keeps_going_until_everything_is_queued(self, sdr):
        sizes = []
        sdr.device._returns["write_tx"] = lambda x, timeout, slot=0: sizes.append(len(x)) or min(len(x), 3)
        sdr.device._returns["tx_error"] = lambda: ""
        sdr.start_tx()
        assert sdr.write(np.zeros(8, np.complex64)) == 8 and sizes == [8, 5, 2]

    def test_write_reports_a_dead_transmitter(self, sdr):
        sdr.device._returns["write_tx"] = lambda x, timeout, slot=0: 0
        sdr.device._returns["tx_error"] = lambda: "LIBUSB_ERROR_IO"
        sdr.start_tx()
        with pytest.raises(err.StreamStalled):
            sdr.write(np.zeros(8, np.complex64))


class TestImages:
    def test_an_existing_image_is_used_as_is(self, tmp_path, monkeypatch):
        (tmp_path / "usrp_b210_fpga.bin").write_bytes(b"custom")
        (tmp_path / "usrp_b200_fw.hex").write_bytes(b"custom")
        monkeypatch.setenv("UHD_IMAGES_DIR", str(tmp_path))
        monkeypatch.setattr(images, "SYSTEM_DIRS", ())
        assert images.configure() == tmp_path

    @pytest.mark.parametrize("only", ["usrp_b210_fpga.bin", "usrp_b200_fw.hex"])
    def test_it_takes_both_the_firmware_and_an_fpga_image(self, tmp_path, only):
        (tmp_path / only).write_bytes(b"x")
        assert not images.has_images(tmp_path)

    def test_nothing_is_downloaded_on_its_own(self, tmp_path, monkeypatch):
        from pysdrlib import images as downloads
        monkeypatch.delenv("UHD_IMAGES_DIR", raising=False)
        monkeypatch.delenv("PYSDRLIB_IMAGES", raising=False)
        monkeypatch.setattr(images, "SYSTEM_DIRS", ())
        monkeypatch.setattr(images, "cache_dir", lambda: tmp_path / "none")
        monkeypatch.setattr(downloads, "fetch", lambda *a, **k: pytest.fail("images must not be downloaded implicitly"))
        assert images.prepare(None, "") is None


def test_config_limits_are_the_b210s():
    assert (config.freq[0].lo, config.freq[0].hi) == (50e6, 6e9)
    assert config.stage("rx", "PGA").max == 76 and config.stage("tx", "PGA").max == 89.75 and config.stage("tx", "PGA").step == 0.25


def test_error_classes_derive_from_UHDError():
    for name in ("NOT_FOUND", "NOT_OPEN", "USB", "TIMEOUT", "OVERFLOW", "OTHER"):
        assert issubclass(getattr(lib_err, name), lib_err.UHDError)


class TestSharedMasterClock:
    """RX and TX rates come from one master clock: setting one never silently changes the other"""

    @pytest.fixture
    def radio(self, sdr):
        """A radio whose rates are the master clock over a whole decimation, which a new clock recomputes"""
        state = {"mcr": 40e6, "rx": 10e6, "tx": 10e6}
        def actual(rate):
            return state["mcr"] / max(1, round(state["mcr"] / rate))
        def clock(mcr):
            state.update(mcr=mcr)
            state.update(rx=actual(state["rx"]), tx=actual(state["tx"]))
        sdr.device._returns.update(
            get_master_clock_rate=lambda: state["mcr"], set_master_clock_rate=clock,
            set_rx_rate=lambda r, c=0: state.update(rx=actual(r)), get_rx_rate=lambda c=0: state["rx"],
            set_tx_rate=lambda r, c=0: state.update(tx=actual(r)), get_tx_rate=lambda c=0: state["tx"],
            is_streaming=lambda: sdr.state["rx"], is_transmitting=lambda: sdr.state["tx"])
        return state

    def test_an_odd_decimation_is_logged_once(self, sdr, radio, caplog):
        sdr.set_setting("master_clock_rate", 40e6)
        with caplog.at_level("INFO", logger=sdr.log.name):
            sdr.set_rx_sample_rate(8e6)   # 40 / 8: 5
            sdr.set_rx_sample_rate(8e6)
            sdr.set_rx_sample_rate(10e6)  # 4: even
        odd = [r for r in caplog.records if "(odd)" in r.getMessage()]
        assert len(odd) == 1 and "decimates by 5" in odd[0].getMessage()
        sdr.set_setting("master_clock_rate", 0)

    def test_the_rate_asked_for_comes_back_after_a_pinned_clock(self, sdr, radio):
        sdr.set_rx_sample_rate(4e6)
        sdr.set_setting("master_clock_rate", 61.44e6)   # 61.44 / 15: 4.096 MS/s
        assert sdr.get_rx_sample_rate() == pytest.approx(4.096e6)
        sdr.set_setting("master_clock_rate", 0)
        assert sdr.get_rx_sample_rate() == radio["rx"] == pytest.approx(4e6)

    def test_a_rate_set_while_stopped_is_not_limited_by_the_last_streams_channels(self, sdr, radio):
        sdr.set_rx_sample_rate(4e6)
        sdr.start_rx(channels=(0, 1))
        sdr.stop_rx()
        sdr.strict = True
        assert sdr.set_rx_sample_rate(56e6) == pytest.approx(56e6) and radio["mcr"] == pytest.approx(56e6)
        sdr.start_rx(channels=(0,))
        assert radio["rx"] == pytest.approx(56e6)

    def test_starting_the_last_two_channels_fits_a_rate_set_since(self, sdr, radio):
        sdr.set_rx_sample_rate(4e6)
        sdr.start_rx(channels=(0, 1))
        sdr.stop_rx()
        sdr.set_rx_sample_rate(20e6)   # 40 MHz suits one channel
        sdr.start_rx()                 # ... and these two need at most 30.72
        assert radio["mcr"] <= 30.72e6 and radio["rx"] == pytest.approx(20e6)
        sdr.stop_rx()
        sdr.set_rx_sample_rate(56e6)
        with pytest.warns(Warning, match="USB"):
            sdr.start_rx()
        assert radio["mcr"] <= 30.72e6 and radio["rx"] == sdr.get_rx_sample_rate() == pytest.approx(30.72e6)
        assert sdr.read_available()[1] == 0 and sdr.stream_start()["rate"] == [[0, 30.72e6], [1, 30.72e6]]

    def test_a_rate_made_by_the_ddc_stays_when_a_new_clock_moves_the_hardwares(self, sdr, radio):
        assert sdr.set_rx_sample_rate(100e3) == 100e3   # (200 kS/s from the hardware, decimated by 2)
        radio["mcr"] = 32.5e6                           # another transmit rate's clock: 200 kS/s is now 200,617
        sdr._reapply_rate("rx", 200e3, radio["mcr"])
        assert sdr.get_rx_sample_rate() == 100e3
        assert sdr._ddc_source == pytest.approx(200_617, abs=1) and sdr._ddc_rate == 100e3

    def test_a_rate_made_by_the_ddc_stays_when_the_clock_is_pinned(self, sdr, radio):
        sdr.set_rx_sample_rate(44.1e3)
        sdr.set_setting("master_clock_rate", 61.44e6)
        assert sdr.get_rx_sample_rate() == 44.1e3 and sdr._ddc_source == pytest.approx(radio["rx"], abs=1)
        sdr.set_setting("master_clock_rate", 0)
        assert sdr.get_rx_sample_rate() == 44.1e3 and sdr._ddc_source == pytest.approx(radio["rx"], abs=1)

    def test_initialize_at_a_ddc_rate_does_not_warn_of_the_transmit_rate(self, sdr, radio, recwarn):
        sdr.initialize(freq=100e6, rate=44.1e3)   # (the transmitter has no DDC: it runs at its lowest)
        assert sdr.get_rx_sample_rate() == 44.1e3 and not [w for w in recwarn if "greater than" in str(w.message)]

    def test_a_clock_that_gives_both_rates_is_chosen(self, sdr, radio):
        sdr.set_rx_sample_rate(7.68e6)
        sdr.set_tx_sample_rate(10.24e6 / 2)   # 30.72 MHz gives both: 30.72 / 7.68 = 4, / 5.12 = 6
        assert radio["mcr"] == pytest.approx(30.72e6)
        assert radio["rx"] == pytest.approx(7.68e6) and radio["tx"] == pytest.approx(5.12e6)

    def test_a_receive_rate_the_clock_cannot_keep_is_reported(self, sdr, radio):
        sdr.set_rx_sample_rate(10e6)
        with pytest.warns(Warning, match="RX rate"):
            sdr.set_tx_sample_rate(7e6)
        assert sdr.get_tx_sample_rate() == pytest.approx(7e6)
        assert radio["rx"] != 10e6 and sdr.get_rx_sample_rate() == radio["rx"] == sdr._rx_rate

    def test_a_transmit_rate_the_clock_cannot_keep_is_reported_even_when_strict(self, sdr, radio):
        sdr.set_tx_sample_rate(10e6)
        sdr.strict = True
        with pytest.warns(Warning, match="TX rate"):
            assert sdr.set_rx_sample_rate(7e6) == pytest.approx(7e6)
        assert sdr.get_tx_sample_rate() == radio["tx"] != 10e6

    def test_a_transmit_rate_that_would_interrupt_reception_is_refused(self, sdr, radio):
        sdr.set_rx_sample_rate(10e6)
        sdr.start_rx()
        sdr.device.calls.clear()
        with pytest.raises(err.Busy, match="stop_rx"):
            sdr.set_tx_sample_rate(7e6)
        assert not {"stop_rx", "start_rx", "set_master_clock_rate", "set_tx_rate"} & set(sdr.device.names())
        assert sdr.get_rx_sample_rate() == sdr._rx_rate == 10e6 and sdr.get_tx_sample_rate() is None

    def test_one_the_running_clock_gives_is_not(self, sdr, radio):
        sdr.set_rx_sample_rate(10e6)
        sdr.start_rx()
        assert sdr.set_tx_sample_rate(5e6) == 5e6 and "set_master_clock_rate" not in sdr.device.names()

    def test_nor_is_one_the_running_clock_gives_where_another_would_suit_both_better(self, sdr, radio):
        sdr.set_rx_sample_rate(10e6)
        with pytest.warns(Warning):
            sdr.set_tx_sample_rate(7e6)       # 28 MHz: RX runs at a third of it, an odd decimation
        sdr.start_rx()
        assert sdr.set_tx_sample_rate(14e6) == 14e6 and radio["mcr"] == 28e6

    def test_two_transmit_channels_that_would_interrupt_reception_are_refused(self, sdr, radio):
        sdr.set_rx_sample_rate(10e6)   # 40 MHz: more than two channels allow
        sdr.start_rx()
        sdr.device.calls.clear()
        with pytest.raises(err.Busy, match="stop_rx"):
            sdr.start_tx(channels=(0, 1))
        assert not {"stop_rx", "set_master_clock_rate", "set_tx_channels"} & set(sdr.device.names())
        assert sdr.tx_channels == (0,) and not sdr.state["tx"]

    def test_the_rates_are_kept_under_a_frequency_correction(self, sdr, radio):
        radio.update(mcr=7e6)
        sdr.set_freq_correction(20)
        sdr.set_rx_sample_rate(10e6)
        sdr.set_tx_sample_rate(5e6)
        sdr.set_rx_sample_rate(1e6)   # moves the clock: the corrected TX rate must be asked for again, and fits
        assert sdr.get_tx_sample_rate() == pytest.approx(5e6)


@pytest.mark.parametrize("kwargs, asked", [({}, "type=b200"), ({"serial": "A1"}, "type=b200,serial=A1"),
                                           ({"args": "type=b200,name=x"}, "type=b200,name=x")])
def test_a_b2xx_is_opened_as_one(monkeypatch, kwargs, asked):
    """Without a type, UHD asks every driver it has, the network's included"""
    spec = BY_NAME["uhd"]
    lib, seen = fake_lib(spec, None), []
    opened = lib.uhd.open
    lib.uhd.open = lambda args: seen.append(args) or opened(args)
    monkeypatch.setattr(spec.device_module, "lib", lib)
    spec.device_class().open(**kwargs)
    assert seen == [asked]


class TestOneOwner:
    """UHD would hand a second open in this process the same radio"""
    @pytest.fixture
    def two(self, make_sdr, monkeypatch):
        """Opens over fake units: `units` are the serials `find` lists, `opened` the addresses opened"""
        import sys
        first = make_sdr()
        native = sys.modules[type(first).__module__].lib.uhd
        units, opened = ["A1"], []
        def open_(args=""):
            opened.append(args)
            serial = next((p[7:] for p in args.split(",") if p.startswith("serial=")), units[0])
            return FakeDevice({**UHD_FAKE, "info": lambda: {"mboard_serial": serial}})
        monkeypatch.setattr(native, "open", open_)
        monkeypatch.setattr(native, "find", lambda args="": [{"serial": s} for s in units])
        made = [first, type(first)()]
        yield made, units, opened
        for sdr in made:
            if sdr.state["open"]:
                sdr.close()

    @pytest.mark.parametrize("kwargs", [{}, {"serial": "A1"}])
    def test_a_unit_that_is_open_is_not_opened_again(self, two, kwargs):
        (a, b), _, opened = two
        a.open()
        with pytest.raises(err.Busy, match="A1 is open already"):
            b.open(**kwargs)
        assert len(opened) == 1 and not b.state["open"]     # the radio was not touched
        a.close()
        b.open(**kwargs)
        assert b.state["open"]

    def test_another_unit_is_taken_instead(self, two):
        (a, b), units, opened = two
        units.append("B2")
        a.open()
        b.open()
        assert "serial=B2" in opened[-1] and b.state["open"]

    def test_the_same_unit_reached_another_way_is_closed_again(self, two, monkeypatch):
        (a, b), units, _ = two
        a.open()
        units.clear()       # (not listed, as a network radio not named in the address)
        units.append("")
        import sys
        native = sys.modules[type(a).__module__].lib.uhd
        monkeypatch.setattr(native, "find", lambda args="": [])
        monkeypatch.setattr(native, "open", lambda args="": FakeDevice({**UHD_FAKE, "info": lambda: {"mboard_serial": "A1"}}))
        with pytest.raises(err.Busy, match="A1"):
            b.open()


class TestRefusedRate:
    @pytest.mark.parametrize("direction", ["rx", "tx"])
    def test_a_refused_rate_is_not_kept_for_later(self, sdr, direction):
        getattr(sdr, f"set_{direction}_sample_rate")(2e6)

        def refuse(*args):
            raise RuntimeError("no")

        native = sdr.device
        original = native._returns.get(f"set_{direction}_rate")
        native._returns[f"set_{direction}_rate"] = refuse
        with pytest.raises(RuntimeError):
            getattr(sdr, f"set_{direction}_sample_rate")(5e6)
        assert sdr._hw_rate(direction) == pytest.approx(2e6)


def test_a_change_that_restarts_the_stream_waits_for_a_timed_start(make_sdr):
    sdr = make_sdr()
    sdr.open()
    sdr.device._returns.update(time_now=lambda: 10.0, is_streaming=lambda: sdr.state["rx"], is_transmitting=lambda: False)
    sdr.start_rx(at=10.3)
    with pytest.raises(err.Busy, match="timed start"):
        sdr.set_setting("master_clock_rate", 32e6)
    assert not calls(sdr, "pause_rx") and not calls(sdr, "set_master_clock_rate")
    time.sleep(0.35)
    sdr.set_setting("master_clock_rate", 32e6)     # started: paused around it, as any stream
    assert calls(sdr, "pause_rx") and calls(sdr, "resume_rx")
    sdr.stop_rx()
    sdr.close()
