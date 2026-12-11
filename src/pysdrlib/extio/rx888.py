from ..base.native import NativeDevice
from ..base import convert, usb
from ..base.caps import Capabilities, GainStage, Range, Setting
from .. import err, units

from . import lib, settings

class RX888(NativeDevice):
    TUNE_AT_OPEN = True
    DDC_IN_DEVICE = True
    DDC = False   # (its rates are all made by the DDC in the extension)
    NAME = "RX-888"
    CLIENT_OPEN_ARGS = ()
    # The ADC runs at 64 MHz, and pysdrlib's DDC makes any rate from 10 kS/s to half that (all of its band).
    # Both gain stages are in dB and move in model- and input-dependent steps (HF: attenuator -31.5..0, VGA about
    # -25..33; VHF: tuner 0..49.6 and -4.7..40.8). These are the outer limits across inputs, what is known before opening;
    # open, `caps` has the active input's own (`gain_follows_freq`).
    CAPS = Capabilities(
        driver="", loss_detection="rate_only",
        freq=[Range(10_000, 1_750_000_000)], default_freq=10_000_000,
        rates=[Range(10_000, 32_000_000)], default_rate=8_000_000,
        gains={"rx": {"RF": GainStage(0, -32, 50, 0), "IF": GainStage(0, -25, 41, 0)}, "tx": {}},
    )
    CAN_TRANSMIT = False
    DUPLEX = False
    SAMPLE_FORMAT = convert.FLOAT32 # the DDC delivers interleaved float32 I/Q
    RETUNE_SETTLE = 0.01   # the DDC moves with its next block (1 ms of ADC samples); the VHF tuner's PLL and the filters take a few ms
    ADC_RATE = 64e6        # the ADC's samples (real, 16-bit) are what crosses USB: the DDC is on the host

    def _usb_most(self, speed, channels):
        """Its ADC's 128 MB/s cross USB whatever the rate: the most rate (32 MS/s) on a link that carries them, none
        on one that doesn't (USB 2)"""
        return self.CAPS.rates[0].hi if usb.carries(speed) >= 2 * self.ADC_RATE else 0.0
    SETTINGS = {
        "dither": Setting(bool, "ADC dither (spreads spurs at the cost of a little noise)", "set_dither", default=False),
        "random": Setting(bool, "ADC output randomizer (cuts digital interference)", "set_random", default=False),
        "pga": Setting(bool, "ADC programmable gain amplifier (+3.5 dB)", "set_pga", default=False),
    }

    device: lib.extio.device   # the extension's device (None until `open`)

    def __init__(self):
        super().__init__()
        self._asked = {}   # {stage: dB asked for}: what each input is given when a retune switches to it

    def _start_rx(self):
        self.device.set_transfer(settings.stream.TRANSFERS)
        super()._start_rx()

    def _open(self):
        # (it comes up with no input selected and its ADC idle, streaming nothing until tuned: `TUNE_AT_OPEN`)
        try:
            return lib.extio.open()
        except lib.err.NOT_FOUND as exc:
            raise err.NoDevice("No RX888 found, or no permission to access it (`pysdrlib udev` gives the rules)") from exc

    def _set_rx_sample_rate(self, rate, channel=0):
        # The DDC makes any rate. A running stream is restarted for another rate, which
        # takes some tenths of a second: paused around the change, so the queue is resized with nothing arriving and what
        # went by is counted as lost (`RxMeta.gaps`)
        restart = self.state["rx"] and rate != self.get_rx_sample_rate(channel)
        with self._reconfiguring():
            if restart:
                self.device.pause_rx()
            try:
                actual = self.device.set_sample_rate(rate)
                self.log.info("software DDC from the ADC's %s (real) to %s",
                              units.format(self.ADC_RATE, "Hz"), units.format(actual, "Hz"))
                self._rate_changed(actual)
            finally:
                if restart:
                    self.device.resume_rx()
        return actual
    def _set_rx_freq(self, freq, channel=0):
        was_vhf = self.device.is_vhf
        self.device.set_freq(int(freq))
        if self.device.is_vhf != was_vhf:   # the other input has its own gain steps: record what it is given
            asked = dict(self._asked)
            self._regain(asked, channel)
            self._asked = asked   # (what was asked, not what this input made of it: it may come back)

    # Gain stages, in dB. Their meaning depends on the active input (chosen by the frequency, so set
    # the frequency first): HF direct sampling has an attenuator (RF) and a VGA (IF); VHF/UHF has the
    # tuner's RF and IF gain. The original RX888 has no IF stage on HF.
    def _set_rx_gain(self, gain, channel=0):
        """Total gain: the IF stage takes what it can, the rest goes to the RF stage (or attenuates it)"""
        stages = self.caps.gains["rx"]
        if gain == "default":
            rf, if_ = stages["RF"].default, stages["IF"].default
        else:
            if_ = min(max(gain, stages["IF"].min), stages["IF"].max)
            rf = gain - if_
        return {"rf": self.set_rx_rf_gain(rf, channel=channel), "if": self.set_rx_if_gain(if_, channel=channel)}
    # Each returns the gain the driver set (the active input's nearest step), which is what is reported
    def _set_rx_rf_gain(self, gain, channel=0):
        self._asked["RF"] = gain
        return self._apply_gain("RF", gain)
    def _set_rx_if_gain(self, gain, channel=0):
        self._asked["IF"] = gain
        return self._apply_gain("IF", gain)
    def _apply_gain(self, stage, gain):
        setter = self.device.set_rx_rf_gain if stage == "RF" else self.device.set_rx_if_gain
        made = setter(float(gain))
        return 0.0 if made is None else made   # None: the active input has no such stage

    def _set_bias_t(self, bias):
        """Bias tee on the active input"""
        self.device.set_bias_t(bool(bias))

    def _capabilities(self, caps):
        try:   # (the highest is half the ADC's rate, which a 128 MHz clock doubles)
            caps.rates = [Range(*self.device.sample_rate_range())]
        except Exception:
            pass
        caps.gain_follows_freq = True
        for name, stage in list(caps.gains["rx"].items()):
            steps = self.device.rx_gain_steps(name)
            if steps is None:   # (an extension that can't say: the outer limits)
                continue
            if steps:
                caps.gains["rx"][name] = GainStage(0, min(steps), max(steps), 0, values=tuple(sorted(steps)))
            else:               # this model's input has no such stage
                caps.gains["rx"][name] = GainStage(0, 0, 0, 0)
        return caps

    # ADC controls
    def set_dither(self, enable):
        self.device.set_dither(bool(enable))
    def set_random(self, enable):
        self.device.set_random(bool(enable))
    def set_pga(self, enable):
        self.device.set_pga(bool(enable))
