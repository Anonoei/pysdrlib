from .. import _env, err, images, logger
from ..base import convert
from ..base import sensors as _sensors
from ..base.caps import Capabilities, GainStage, Range, Setting
from ..base.native import MultiChannelNativeDevice
from . import lib, settings

CLOCK_SOURCES = ("internal", "external")
GAIN_MODE = lib.bladerf.GAIN_MODE   # the extension's enum (bound here: tests replace `lib.bladerf` with a fake)

_log = logger.new("bladerf")

def _prepare_images():
    """Let libbladeRF find an FPGA image in pysdrlib's cache (it loads one only when the radio's flash holds none), unless
    the user named a directory. With PYSDRLIB_IMAGES=auto they are fetched first: the size isn't known before open"""
    if _env.get("BLADERF_SEARCH_DIR") and not _env.ours("BLADERF_SEARCH_DIR"):
        return
    if images.auto():
        for name in images.group("bladerf"):
            try:
                images.fetch(name)
            except RuntimeError as exc:   # (a radio with its FPGA in flash needs none)
                _log.warning("%s", exc)
                break
    cache = images.directory("bladerf")
    if cache.is_dir():
        _env.set_ours("BLADERF_SEARCH_DIR", str(cache))

class BladeRF(MultiChannelNativeDevice):
    """Nuand bladeRF 2.0 micro (xA4, xA9) through libbladeRF. Two channels each way: every control takes `channel`, and
    `start_rx(channels=(0, 1))` / `start_tx(channels=(0, 1))` stream both together (coherent: one clock, one LO per
    direction). The bladeRF 1.0 (x40, x115) is not supported: opening one raises `err.NoDevice`.

    The AD9361 has one receive and one transmit synthesizer, so a frequency is shared by a direction's channels. Its sample
    clock is one for the whole radio: setting either direction's rate sets both. Gain, filter and bias tee are per channel.

    The gain is one stage per direction, under libbladeRF's names: the receiver's `full` gain (`set_rx_full_gain`) and the
    transmitter's `dsa` (`set_tx_dsa_gain`, the digital step attenuator: 0 dB is full power, so its values are zero or
    negative), or the generic `set_rx_gain_db`/`set_tx_gain_db` (one stage, in decibels) and `set_rx_gain`/`set_tx_gain` (a `units.dB`, or a fraction of
    the range).
    """
    TUNE_AT_OPEN = True
    NAME = "bladeRF"
    TX_IN_FLIGHT = 129 * 16384   # libbladeRF's stream buffers, and the one being filled (`_set_transfers`: the stream's)
    TX_TAIL_SECONDS = 0.2        # a partly filled one goes once silence has filled it (2048 samples every 20 ms)
    CLIENT_OPEN_ARGS = ("serial", "serial_number")
    RX_ORDERABLE = False   # libbladeRF streams both channels as 0 then 1
    # The receive gain range depends on the frequency (libbladeRF clamps to it): 1 to 77 dB below 1.3 GHz, -4 to 71 up to
    # 4 GHz, -10 to 62 above. The transmit gain is the attenuator's: -89 (libbladeRF takes whole dB) to 0 dB
    CAPS = Capabilities(
        driver="", loss_detection="partial", sensors=("temperature", "clock_source"),
        freq=[Range(70_000_000, 6_000_000_000)], default_freq=915_000_000,
        rates=[Range(520_834, 61_440_000)], default_rate=10_000_000,
        gains={"rx": {"FULL": GainStage(1, -10, 77, 30)}, "tx": {"DSA": GainStage(1, -89, 0, -60)}},
        gain_modes={"rx": ["manual", "agc"], "tx": ["manual"]},
    )
    CAN_TRANSMIT = True
    DUPLEX = True
    SAMPLE_FORMAT = convert.INT12   # SC16 Q11: interleaved signed 16-bit I/Q, 12 significant bits
    # After a retune: bladerf_set_frequency returns only once the AD9361's PLL is locked, ~11 ms for a hop within a band and
    # ~130 ms across bands (100 MHz <-> 2.4/5 GHz, which recalibrates), and the stream mark is taken when it returns. Measured
    # on a bladeRF 2.0 micro xA4 (FPGA 0.16.0, firmware 2.6.0, USB 3) at 2, 10 and 40 MS/s, retuning at random moments
    # between an FM station and a quiet frequency (100 <-> 125 MHz, 100 MHz <-> 5 GHz): at most 2034 samples from before
    # the retune after the mark (2 MS/s), and none at 10 or 40; the level had settled before the mark every time. So one
    # 16384-sample buffer plus 5 ms is margin, checked with flush=True (see `pysdrlib.bladerf`)
    RETUNE_SAMPLES = 16384
    RETUNE_SETTLE = 0.005

    SETTINGS = {
        "clock_output": Setting(bool, "Output the reference clock on the clock output", "_set_clock_output",
                                getter="_get_clock_output", default=False),
    }

    device: lib.bladerf.device   # the extension's device (None until `open`)

    def __init__(self):
        super().__init__()
        self._asked_gain = {}   # {rx channel: dB asked for}: what a retune to another band gives it again
        lib.bladerf.init()

    def _set_transfers(self):
        """libbladeRF's stream buffers for the stream about to start (`settings.stream`), and what depends on them: a
        buffer's samples are what a retune leaves from before it, and the transmit queue holds all of them and one more"""
        stream = settings.stream
        self.device.set_transfer(stream.BUFFERS, stream.BUFFER_SAMPLES, stream.IN_FLIGHT)
        self.caps.retune_samples = stream.BUFFER_SAMPLES
        self.TX_IN_FLIGHT = (stream.BUFFERS + 1) * stream.BUFFER_SAMPLES

    def _start_rx(self):
        self._set_transfers()
        super()._start_rx()

    def _start_tx(self):
        self._set_transfers()
        super()._start_tx()

    def _open(self, serial_number=None, args=""):
        """serial_number: the unit with this serial. args: a libbladeRF device string (e.g. "*:instance=1")"""
        if serial_number is not None:
            args = f"*:serial={serial_number}"
        _prepare_images()
        try:
            device = lib.bladerf.open(args)
        except lib.err.NOT_FOUND as exc:
            raise err.NoDevice("No bladeRF devices found!") from exc
        except lib.err.UNSUPPORTED_BOARD as exc:
            raise err.NoDevice(f"{exc}") from exc
        except lib.err.PERMISSION as exc:
            raise err.NoDevice(f"{exc}: install udev rules (`pysdrlib udev`) or run as root") from exc
        except (lib.err.UPDATE_FW, lib.err.UPDATE_FPGA) as exc:
            raise err.NoDevice(f"{exc}: update it with `bladeRF-cli --flash-firmware` / `--flash-fpga`") from exc
        # libbladeRF opens the receivers in the AD9361's AGC, which overrides any gain set; pysdrlib's gain mode starts at
        # "manual" (get_rx_gain_mode), so make the hardware match it
        for ch in range(device.num_rx_channels()):
            device.set_rx_gain_mode(GAIN_MODE.MGC, ch)
        return device

    # --- tuning --- #
    def _set_rx_sample_rate(self, rate, channel=0):
        actual = self.device.set_rx_rate(float(rate), channel)
        self._rate_changed(actual)
        return actual
    def _set_tx_sample_rate(self, rate, channel=0):
        # The same clock: setting it through the receiver also tells the extension, which stamps received samples by it
        return self._set_rx_sample_rate(rate, channel)

    def _set_rx_freq(self, freq, channel=0):
        before = self.caps.gains["rx"]["FULL"]
        self.device.set_rx_freq(int(freq), channel)
        if self._rx_gain_stage() != before:   # another band: each channel's gain held to its range, and reported as is
            self._forget_caps()
            for ch, gain in dict(self._asked_gain).items():
                self._regain({"FULL": gain}, ch)
                self._asked_gain[ch] = gain
    def _set_tx_freq(self, freq, channel=0):
        self.device.set_tx_freq(int(freq), channel)

    # --- gain: one stage per direction --- #
    def _set_rx_full_gain(self, gain, channel=0):
        self.device.set_rx_gain_stage("full", int(round(gain)), channel)
        self._asked_gain[channel] = gain

    def _rx_gain_stage(self):
        """The receive gain stage where the radio is tuned now (one synthesizer: every channel's)"""
        stage = type(self).CAPS.gains["rx"]["FULL"]
        got = self.device.rx_gain_stage_range("full", 0)
        if got is None:   # (an extension that can't say: the outer limits)
            return stage
        lo, hi = float(got[0]), float(got[1])
        return GainStage(stage.step, lo, hi, min(max(stage.default, lo), hi))
    def _set_tx_dsa_gain(self, gain, channel=0):
        self.device.set_tx_gain_stage("dsa", int(round(gain)), channel)

    def _set_bias_t(self, bias):
        for ch in self._channels("rx"):
            self.device.set_rx_bias_tee(bool(bias), ch)

    # --- generic controls --- #
    def _capabilities(self, caps):
        d = self.device
        caps.channels = {"rx": d.num_rx_channels(), "tx": d.num_tx_channels()}
        # one synthesizer per direction; one sample clock for everything; the rest is per channel
        caps.shared = {"freq": "direction", "rate": "device", "gain": "channel", "bandwidth": "channel", "antenna": "channel"}
        caps.bandwidths = {"rx": [Range(*d.rx_bandwidth_range(0)[:2])], "tx": [Range(*d.tx_bandwidth_range(0)[:2])]}
        caps.gain_follows_freq = True
        caps.gains["rx"]["FULL"] = self._rx_gain_stage()
        caps.clock_sources = list(CLOCK_SOURCES)
        caps.info.update({k: v for k, v in d.info().items() if v})
        return caps

    def _get_bandwidth(self, direction, channel=0):
        return (self.device.get_rx_bandwidth if direction == "rx" else self.device.get_tx_bandwidth)(channel)

    def _set_gain_mode(self, direction, mode, channel=0):
        if direction == "tx":
            raise err.NotSupported(f"{type(self).NAME} has no TX gain modes")
        # "agc" is libbladeRF's default mode: the AD9361's slow-attack AGC
        self.device.set_rx_gain_mode(GAIN_MODE.DEFAULT if mode == "agc" else GAIN_MODE.MGC, channel)
    def _set_clock_source(self, name):
        self.device.set_clock_select(name)

    # --- settings --- #
    def _set_clock_output(self, enable):
        self.device.set_clock_output(bool(enable))
    def _get_clock_output(self):
        return self.device.get_clock_output()

    # --- sensors --- #
    def _sensors(self, channel):
        """The board's: "mboard.rfic_temperature" [deg C] and "mboard.pll_locked" """
        return {f"mboard.{k}": float(v) if k == "rfic_temperature" else v == "true"
                for k, v in self.device.sensors().items()}
    def _standard_sensors(self, raw, channel):
        """temperature from the RFIC and the clock source libbladeRF says. No ref_locked: `pll_locked` is the reference
        tracking PLL's, which only a program that enables it (pysdrlib doesn't) gets to lock"""
        out = {"clock_source": self.device.get_clock_select()}
        temperature = _sensors.celsius(raw.get("mboard.rfic_temperature"))
        if temperature is not None:
            out["temperature"] = temperature
        return out
    def _get_clock_source(self):
        return self.device.get_clock_select()
