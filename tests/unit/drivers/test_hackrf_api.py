"""HackRF's own Python behaviour over a fake driver. What every device does is in test_device_contract.py."""
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from support.devices import BY_NAME

# A device whose vendor library cannot be built here (missing system packages) is skipped, not failed
pytest.importorskip("pysdrlib.hackrf", exc_type=ImportError)

from pysdrlib import units
from pysdrlib import err
from pysdrlib.hackrf import Device as HackRF

config = HackRF.CAPS
from pysdrlib.hackrf.lib import err as lib_err


@pytest.fixture
def spec():
    return BY_NAME["hackrf"]


def calls(sdr, name):
    return sdr.device.of(name)


def test_open_by_serial(make_sdr):
    sdr = make_sdr()
    sdr.open(serial_number="abc123")
    assert sdr.state["open"]


class TestSpecificGainBackend:
    """The `_set_*` hooks are the contract between HackRF and the driver."""

    def test_rx_rf_enables_the_amp(self, sdr):
        sdr._set_rx_rf_gain(11)
        sdr._set_rx_rf_gain(0)
        assert calls(sdr, "set_rx_rf_gain") == [(True,), (False,)]

    def test_rx_if_is_the_lna(self, sdr):
        sdr._set_rx_if_gain(24)
        assert calls(sdr, "set_rx_if_gain") == [(24,)]

    def test_rx_bb_is_the_vga(self, sdr):
        sdr._set_rx_bb_gain(30)
        assert calls(sdr, "set_rx_bb_gain") == [(30,)]

    def test_tx_rf_enables_the_amp(self, sdr):
        sdr._set_tx_rf_gain(11)
        assert calls(sdr, "set_tx_rf_gain") == [(True,)]

    def test_tx_if_is_the_txvga(self, sdr):
        sdr._set_tx_if_gain(20)
        assert calls(sdr, "set_tx_if_gain") == [(20,)]

    def test_bias_t_is_the_antenna_port_power(self, sdr):
        sdr.set_bias_t(True)
        assert calls(sdr, "set_antenna_enable") == [(True,)]


class TestSpecificGainPublic:
    @pytest.mark.parametrize("setter,value,driver", [
        ("set_rx_rf_gain", 11, "set_rx_rf_gain"), ("set_rx_if_gain", 24, "set_rx_if_gain"),
        ("set_rx_bb_gain", 30, "set_rx_bb_gain"), ("set_tx_rf_gain", 11, "set_tx_rf_gain"),
        ("set_tx_if_gain", 20, "set_tx_if_gain"),
    ])
    def test_reaches_its_driver_call(self, sdr, setter, value, driver):
        assert getattr(sdr, setter)(value) == value
        assert calls(sdr, driver) == [(bool(value) if driver.endswith("_rf_gain") else value,)]

    def test_off_step_values_are_lowered_with_a_warning(self, sdr):
        with pytest.warns(Warning):
            assert sdr.set_rx_if_gain(20) == 16   # LNA moves in 8 dB steps


class TestTotalGain:
    def test_rx_default_programs_the_lna_and_vga(self, sdr):
        sdr.set_rx_gain()
        assert calls(sdr, "set_rx_if_gain") == [(config.stage("rx", "IF").default,)]
        assert calls(sdr, "set_rx_bb_gain") == [(config.stage("rx", "BB").default,)]

    def test_tx_uses_the_amp_only_when_the_txvga_cannot_supply_it(self, sdr):
        sdr.set_tx_gain(units.dB(45))   # the TXVGA reaches 47 dB on its own: the amp is switched off, whatever it was
        assert calls(sdr, "set_tx_rf_gain") == [(False,)] and calls(sdr, "set_tx_if_gain")[-1] == (45,)
        sdr.device.calls.clear()
        sdr.set_tx_gain(units.dB(58))   # max: the 11 dB amp plus 47 dB of TXVGA
        assert calls(sdr, "set_tx_rf_gain") == [(True,)] and calls(sdr, "set_tx_if_gain") == [(47,)]


class TestCaps:
    def test_limits(self):
        assert [(r.lo, r.hi) for r in config.freq] == [(1_000_000, 6_000_000_000)]
        assert [(r.lo, r.hi) for r in config.rates] == [(2_000_000, 20_000_000)]

    @pytest.mark.parametrize("name,step,lo,hi", [
        ("RX_RF", 11, 0, 11), ("RX_IF", 8, 0, 40), ("RX_BB", 2, 0, 62),
        ("TX_RF", 11, 0, 11), ("TX_IF", 1, 0, 47),
    ])
    def test_gain_ranges(self, name, step, lo, hi):
        direction, stage = name.split("_")
        spec = config.stage(direction, stage)
        assert (spec.step, spec.min, spec.max) == (step, lo, hi)


@pytest.mark.parametrize("name", [
    "INVALID_PARAM", "NOT_FOUND", "NOT_OPEN", "BUSY", "NO_MEM", "LIBUSB", "THREAD",
    "STREAMING_THREAD_ERR", "STREAMING_STOPPED", "STREAMING_EXIT_CALLED",
    "USB_API_VERSION", "NOT_LAST_DEVICE", "OTHER",
])
def test_error_classes(name):
    assert issubclass(getattr(lib_err, name), lib_err.HackRFError)


class TestTransmit:
    def test_start_sizes_the_queue_for_the_rate(self, sdr):
        sdr.set_rx_sample_rate(10e6)
        sdr.start_tx()
        assert calls(sdr, "set_tx_buffer")[-1] == (int(type(sdr).TX_BUFFER_SECONDS * sdr.get_rx_sample_rate()),)
        assert sdr.device.names()[-1] == "start_tx"
        sdr.stop_tx()
        assert sdr.device.names()[-1] == "stop_tx"

    def test_write_needs_start_tx(self, sdr):
        with pytest.raises(err.NotStreaming):
            sdr.write(np.zeros(4, np.complex64))

    def test_write_hands_over_complex64_whatever_it_was_given(self, sdr):
        got = []
        sdr.device._returns["write_tx"] = lambda x, timeout, slot=0: got.append(x) or len(x)
        sdr.device._returns["tx_error"] = lambda: ""
        sdr.start_tx()
        assert sdr.write(np.ones(8, np.complex128)) == 8
        assert got[0].dtype == np.complex64 and got[0].flags.c_contiguous

    def test_write_reports_a_dead_transmitter(self, sdr):
        sdr.device._returns["write_tx"] = lambda x, timeout, slot=0: 0
        sdr.device._returns["tx_error"] = lambda: "STREAMING_STOPPED"
        sdr.start_tx()
        with pytest.raises(err.StreamStalled):
            sdr.write(np.zeros(8, np.complex64))

    def test_half_duplex_refuses_tx_while_receiving(self, sdr):
        sdr.start_rx()
        with pytest.raises(err.Busy):
            sdr.start_tx()
        assert "start_tx" not in sdr.device.names()

    def test_half_duplex_refuses_rx_while_transmitting(self, sdr):
        sdr.start_tx()
        with pytest.raises(err.Busy):
            sdr.start_rx()


class TestOneAmplifier:
    """The RF amp is one switch for both directions: each keeps its own setting, applied when it streams"""

    def test_transmit_settings_do_not_undo_the_receive_amp(self, sdr):
        sdr.initialize(freq=915e6, rate=10e6, rx_gain={"RF": units.dB(11)})   # initialize sets the TX defaults (amp off) after
        sdr.start_rx()
        assert calls(sdr, "set_rx_rf_gain")[-1] == (True,) and sdr.get_rx_gain_db("RF") == 11

    def test_transmit_uses_its_own_setting(self, sdr):
        sdr.set_tx_gain_db(0, stage="RF")
        sdr.set_rx_gain_db(11, stage="RF")
        sdr.start_tx()
        names = sdr.device.names()
        assert calls(sdr, "set_tx_rf_gain")[-1] == (False,)
        assert max(i for i, n in enumerate(names) if n == "set_tx_rf_gain") < names.index("start_tx")
        sdr.stop_tx()
        sdr.start_rx()
        assert calls(sdr, "set_rx_rf_gain")[-1] == (True,)

    @pytest.mark.parametrize("streaming, other", [("rx", "tx"), ("tx", "rx")])
    def test_the_other_directions_setting_waits_for_its_stream(self, sdr, streaming, other):
        getattr(sdr, f"start_{streaming}")()
        sdr.device.calls.clear()
        getattr(sdr, f"set_{other}_rf_gain")(11)
        assert calls(sdr, "set_rx_rf_gain") == calls(sdr, "set_tx_rf_gain") == []
        getattr(sdr, f"set_{streaming}_rf_gain")(11)
        assert calls(sdr, f"set_{streaming}_rf_gain") == [(True,)]


class TestBandwidth:
    """libhackrf picks a baseband filter at every sample rate change: the one chosen is put back"""

    @pytest.mark.parametrize("direction", ["rx", "tx"])
    def test_a_chosen_filter_survives_a_rate_change(self, sdr, direction):
        getattr(sdr, f"set_{direction}_bandwidth")(1.75e6)
        sdr.device.calls.clear()
        sdr.set_rx_sample_rate(10e6)
        assert sdr.device.names().index("set_sample_rate") < sdr.device.names().index("set_baseband_filter_bandwidth")
        assert calls(sdr, "set_baseband_filter_bandwidth") == [(1_750_000,)]

    def test_with_none_chosen_libhackrfs_stays(self, sdr):
        sdr.set_rx_sample_rate(10e6)
        assert calls(sdr, "set_baseband_filter_bandwidth") == []


class TestRateRightAfterStart:
    """A HackRF's rate changed as its stream starts breaks the stream: the change waits for the first samples"""

    def test_it_waits_for_them(self, sdr):
        sdr.start_rx()
        arrived = []
        def transfer():
            arrived.append(len(calls(sdr, "set_sample_rate")))
            sdr.device.deliver(bytes(4096))
        before = len(calls(sdr, "set_sample_rate"))
        timer = threading.Timer(0.05, transfer)
        timer.start()
        sdr.set_rx_sample_rate(8e6)
        timer.join()
        assert arrived == [before] and len(calls(sdr, "set_sample_rate")) == before + 1   # (nothing set until they came)

    def test_a_stream_that_has_delivered_or_a_stopped_one_does_not_wait(self, sdr):
        sdr.FIRST_SAMPLES_WAIT = 30
        began = time.monotonic()
        sdr.set_rx_sample_rate(8e6)
        sdr.start_rx()
        sdr.device.deliver(bytes(4096))
        sdr.set_rx_sample_rate(4e6)
        sdr.set_rx_sample_rate(8e6)   # (the queue is new, and empty: the stream is not)
        assert time.monotonic() - began < 5

    def test_a_stream_that_delivers_nothing_is_not_waited_for_for_ever(self, sdr):
        sdr.FIRST_SAMPLES_WAIT = 0.1
        sdr.start_rx()
        sdr.set_rx_sample_rate(8e6)
        assert calls(sdr, "set_sample_rate")[-1] == (8_000_000,)


def test_a_radio_open_here_keeps_its_serial_in_find(sdr, monkeypatch):
    """Windows gives no serial for a USB radio that is open: it must not look like another one"""
    import pysdrlib.hackrf
    sdr.caps.info["serial"] = "held-serial"

    class Listing:
        def __init__(self, serials):
            self.serial_numbers, self.usb_board_ids = serials, [0x6089] * len(serials)

        def close(self):
            pass

    def found(*serials):
        lib = SimpleNamespace(hackrf=SimpleNamespace(device_list=lambda: Listing(list(serials))))
        monkeypatch.setattr(pysdrlib.hackrf, "lib", lib)
        return [(i.serial, i.open_args["serial"]) for i in pysdrlib.hackrf.find()]

    assert found(None) == [("held-serial", "held-serial")]
    assert found("other", None) == [("other", "other"), ("held-serial", "held-serial")]
    assert found(None, None) == [("held-serial", "held-serial"), (None, None)]   # (one is another program's)
    assert found("held-serial", None) == [("held-serial", "held-serial"), (None, None)]   # (not twice)
    sdr.close()
    assert found(None) == [(None, None)]


def test_a_stream_asks_for_the_transfers_the_settings_say(sdr, monkeypatch):
    from pysdrlib.hackrf import settings
    monkeypatch.setattr(settings.stream, "RX_TRANSFERS", 8)
    monkeypatch.setattr(settings.stream, "RX_TRANSFER_BYTES", 65536)
    sdr.initialize(freq=100e6, rate=10e6)
    sdr.start_rx()
    assert calls(sdr, "set_transfer")[-1] == (8, 65536)
    assert sdr.caps.retune_samples == 32768


def test_transmit_keeps_the_transfers_it_had(sdr):
    sdr.initialize(freq=100e6, rate=10e6)
    sdr.start_tx()
    assert calls(sdr, "set_transfer")[-1] == (4, 262144)
    assert sdr.TX_IN_FLIGHT == 5 * 131072
