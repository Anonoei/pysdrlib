import dataclasses

from ..base.native import NativeDevice
from ..base import convert
from ..base.caps import Capabilities, GainStage, Range
from .. import err

from . import lib, settings

class RTLSDR(NativeDevice):
    TUNE_AT_OPEN = True
    NAME = "RTL-SDR"
    CLIENT_OPEN_ARGS = ("serial", "serial_number", "index")
    REMOTE_METHODS = ("set_agc",)
    # The R820T/R820T2/R828D tuner on nearly every current dongle. The older E4000 (52 - 2200 MHz, with a gap) and
    # FC00xx tuners differ; the driver rejects what they can't tune.
    # The RTL2832U accepts 225,001 - 300,000 and 900,001 - 3,200,000 Hz (`SAMPLE_RATE_GAP` is between them). Over
    # about 2.56 MHz a dongle usually drops samples: the chip's limit, not USB's (it is a USB 2.0 device, and USB 2.0
    # high speed carries some 20 MS/s of its 8-bit I/Q).
    # Tuner gain in dB. It moves in uneven steps (R820T: 0, 0.9, 1.4, 2.7, ... 49.6), which the driver snaps to the
    # nearest of (the real table is read once open).
    CAPS = Capabilities(
        driver="", loss_detection="rate_only",
        freq=[Range(24_000_000, 1_766_000_000)], default_freq=100_000_000,
        rates=[Range(225_001, 300_000), Range(900_001, 3_200_000)], default_rate=2_400_000, reliable_rate=2_560_000,
        gains={"rx": {"RF": GainStage(0, 0, 50, 30)}, "tx": {}},
        gain_modes={"rx": ["manual", "agc"], "tx": ["manual"]},
    )
    # The RTL-SDR Blog V4 (and V4L) has an upconverter that librtlsdr switches in below 28.8 MHz: HF from 500 kHz
    UPCONVERTING = (("RTLSDRBlog", "Blog V4"), ("RTLSDRBlog", "Blog V4L"))
    UPCONVERTER_MIN = 500_000
    SAMPLE_RATE_GAP = (300_000, 900_001)   # rates between these are not accepted (exclusive low, inclusive high)
    CAN_TRANSMIT = False
    DUPLEX = False
    SAMPLE_FORMAT = convert.UINT8 # the RTL2832U delivers interleaved unsigned 8-bit I/Q, offset binary
    TRANSFER_SAMPLES = 32768   # the most one USB transfer holds (64 KiB; about 5 ms of samples is what is asked for)
    # After a retune: up to two transfers were filled before it (`caps.retune_samples` is the stream's own, from
    # `_start_rx` on), and the tuner's PLL takes a few milliseconds
    RETUNE_SAMPLES = 2 * 32768
    RETUNE_SETTLE = 0.005

    device: lib.rtl_sdr.device   # the extension's device (None until `open`)

    def __init__(self):
        super().__init__()
        self._ppm_hw = 0   # whole ppm the hardware corrects (see set_freq_correction)

    def _open(self, serial_number=None, index=0):
        """Open the dongle with this serial number, or else the `index`th one attached"""
        try:
            if serial_number is None:
                device = lib.rtl_sdr.open(index)
            else:
                device = lib.rtl_sdr.open_by_serial(serial_number)
        except lib.err.NOT_FOUND as exc:
            raise err.NoDevice("No RTL-SDR devices found!") from exc
        except lib.err.OPEN_FAILED as exc:
            raise err.NoDevice(str(exc)) from exc
        if self._ppm_hw:   # a reopened dongle starts uncorrected: give it back the correction still reported
            try:
                device.set_freq_correction(self._ppm_hw)
            except BaseException:
                device.close()
                raise
        return device

    def _set_rx_sample_rate(self, rate, channel=0):
        low, high = self.SAMPLE_RATE_GAP
        chosen = None   # the rate set, where it isn't the one asked for
        if low < rate < high: # the hardware has no rates between these
            snapped = low if rate - low < high - rate else high
            self._invalid(f"Sample rate must be at most {low:,} or at least {high:,}, using {snapped:,}")
            rate = chosen = snapped
        actual = self.device.set_sample_rate(int(rate))
        if abs(actual - rate) >= 1:
            self._invalid(f"Sample rate {rate:,} is not available, using {actual:,}")
            chosen = actual
        self._rate_changed(chosen)
        return chosen
    def _start_rx(self):
        self.device.set_transfer(settings.rtlsdr.TRANSFER_SECONDS, settings.rtlsdr.TRANSFERS)
        super()._start_rx()
        transfer = self.device.transfer_samples
        if isinstance(transfer, int) and transfer > 0:
            self.caps.retune_samples = 2 * transfer
    def _set_rx_freq(self, freq, channel=0):
        self.device.set_freq(int(freq))

    # The tuner has a single gain control, with discrete steps; the driver snaps to the nearest.
    # `set_rx_gain` is the same control.
    def _set_rx_gain(self, gain, channel=0):
        if gain == "default":
            gain = self.caps.gains["rx"]["RF"].default
        return {"rf": self.set_rx_rf_gain(gain, channel=channel)}
    def _set_rx_rf_gain(self, gain, channel=0):
        self.device.set_rx_rf_gain(float(gain))
        self._record_gain_mode("rx", "manual", channel)   # setting a gain turns the tuner's automatic gain off

    def set_agc(self, enable):
        """Let the tuner choose its gain, or (False) return to the gain last set: `set_rx_gain_mode("agc" / "manual")`"""
        self.set_rx_gain_mode("agc" if enable else "manual")

    def _set_bias_t(self, bias):
        """Bias tee on the antenna port (RTL-SDR Blog V3 and V4 only; no effect on other dongles)"""
        self.device.set_bias_t(bool(bias))

    def set_freq_correction(self, ppm, channel=0, accuracy=None):
        """Correct for the crystal's frequency error, in parts per million: whole ppm in the hardware (tuner and
        resampler), the fraction left over in what it is asked for. accuracy: as `Device.set_freq_correction`"""
        self._ensure_open("set_freq_correction")
        self._finite(float(ppm), "Frequency correction")
        whole = int(round(ppm))
        self.device.set_freq_correction(whole)
        self._ppm_hw = whole
        super().set_freq_correction(ppm - whole, channel, accuracy)
        return ppm
    def get_freq_correction(self, channel=0):
        return self._ppm_hw + super().get_freq_correction(channel)

    # --- generic controls --- #
    def _capabilities(self, caps):
        low, high = self.SAMPLE_RATE_GAP
        lo, hi = caps.rates[0].lo, caps.rates[-1].hi
        caps.rates = [Range(lo, low), Range(high, hi)]
        try:
            tuner = self.device.tuner
            if isinstance(tuner, str):
                caps.info["tuner"] = tuner
            steps = tuple(self.device.gains())
            if steps:   # the tuner's own table
                stage = caps.gains["rx"]["RF"]
                caps.gains["rx"]["RF"] = dataclasses.replace(stage, min=min(steps), max=max(steps), values=steps)
        except Exception:   # (a radio that can't say: the declared table stands)
            self.log.debug("no tuner gain table", exc_info=True)
        try:
            caps.info["manufacturer"], caps.info["product"], caps.info["serial"] = self.device.usb_strings()
            if (caps.info["manufacturer"], caps.info["product"]) in self.UPCONVERTING:
                caps.freq = [Range(self.UPCONVERTER_MIN, caps.freq[-1].hi)]
        except Exception:   # (no strings to name it by)
            self.log.debug("no USB strings", exc_info=True)
        return caps

    def _set_gain_mode(self, direction, mode, channel=0):
        self.device.set_agc(mode == "agc")
