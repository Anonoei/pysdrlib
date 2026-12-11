import time

from ..base.native import NativeDevice
from ..base import convert
from ..base.caps import Capabilities, GainStage, Range
from .. import err

from . import lib, settings

# The analog baseband filter bandwidths [Hz] the MAX2837 has
BASEBAND_FILTERS = (
    1_750_000,  2_500_000,  3_500_000,  5_000_000,
    5_500_000,  6_000_000,  7_000_000,  8_000_000,
    9_000_000, 10_000_000, 12_000_000, 14_000_000,
    15_000_000, 20_000_000, 24_000_000, 28_000_000,
)

class HackRF(NativeDevice):
    TUNE_AT_OPEN = True
    NAME = "HackRF"
    TX_IN_FLIGHT = 5 * 131072   # libhackrf's four USB transfers, and one for the radio's own buffer (`_set_transfers`: the stream's)
    TX_TAIL_SECONDS = 0.02
    FIRST_SAMPLES_WAIT = 0.5   # the longest a rate change waits for a stream that has just started to deliver
    CLIENT_OPEN_ARGS = ("serial", "serial_number")
    CAPS = Capabilities(
        driver="", loss_detection="rate_only",
        freq=[Range(1_000_000, 6_000_000_000)], default_freq=900_000_000,
        rates=[Range(2_000_000, 20_000_000)], default_rate=10_000_000,
        gains={
            "rx": {"RF": GainStage(11, 0, 11, 0),    # RF amplifier, both Tx and Rx
                   "IF": GainStage(8, 0, 40, 16),    # LNA
                   "BB": GainStage(2, 0, 62, 16)},   # VGA
            "tx": {"RF": GainStage(11, 0, 11, 0),    # RF amplifier
                   "IF": GainStage(1, 0, 47, 0)},    # TXVGA
        },
    )
    CAN_TRANSMIT = True
    DUPLEX = False
    SAMPLE_FORMAT = convert.INT8 # libhackrf delivers interleaved signed 8-bit I/Q
    # After a retune: the 256 KiB USB transfer being filled (131072 samples) still holds samples from before it,
    # and the synthesizer settles ~0.6 ms later. Measured on a HackRF One (firmware 2024.02.1) at 2, 10 and 20 MS/s,
    # retuning at random moments onto an FM station: at most 131072 + 12352 samples after the mark (20 MS/s);
    # skipping one transfer + 5 ms gave 120/120 clean blocks
    RETUNE_SAMPLES = 131072   # (one transfer of upstream's; the receive stream's own: `_capabilities`, `_set_transfers`)
    RETUNE_SETTLE = 0.005
    # Great Scott Gadgets: start at RF off, IF 16, baseband 16 (the defaults); raise or lower IF and baseband roughly
    # equally; turn the RF amp on when weak signals need it. So a total keeps IF and baseband about equal in dB, and
    # the 11 dB amps are used only when the LNA/VGA (TXVGA) can't reach it
    GAIN_RESERVE = {"rx": ("RF",), "tx": ("RF",)}
    GAIN_BALANCE = "db"

    device: lib.hackrf.device   # the extension's device (None until `open`)

    def __init__(self):
        super().__init__()
        self._amp = {"rx": False, "tx": False}   # the one RF amplifier, as each direction wants it
        self._filter = None                      # the baseband filter bandwidth last chosen (None: libhackrf's own)
        self._starting = False                   # receiving was started, and has not been seen to deliver
        lib.hackrf.init()

    def _open(self, serial_number=None):
        try:
            if serial_number is None:
                device = lib.hackrf.open()
            else:
                device = lib.hackrf.open_by_serial(serial_number)
        except lib.err.NOT_FOUND as exc:
                raise err.NoDevice("No HackRF devices found!") from exc
        return device

    def _await_first_samples(self):
        """A rate changed within a few milliseconds of `start_rx` leaves a HackRF's stream stalled, or delivering a
        fraction of the rate, until it is stopped and started again. Seen on a HackRF One (firmware 2024.02.1): at once it
        failed 9 times in 10, from 10 ms on never. So a change that early waits for the stream's first samples"""
        if not (self._starting and self.state["rx"]):
            return
        end = time.monotonic() + self.FIRST_SAMPLES_WAIT
        while not self.device.rx_stats(0)["total"] and time.monotonic() < end:
            time.sleep(0.001)
        self._starting = False

    def _set_rx_sample_rate(self, rate, channel=0):
        self._await_first_samples()
        self.device.set_sample_rate(int(rate))
        if self._filter is not None:   # libhackrf picks a filter for the rate: put the chosen one back
            self.device.set_baseband_filter_bandwidth(self._filter)
        self._rate_changed()
    def _set_rx_freq(self, freq, channel=0):
        self.device.set_freq(int(freq))

    # HackRF gain stages: RF amp, IF (LNA), baseband (VGA), plus the TX amp and TXVGA.
    # Device-specific controls: `set_rx_if_gain` and the rest are made from CAPS (see Device._make_stage_setters),
    # these apply them. A total (`set_rx_gain`, `set_rx_gain_db`) is split across them by Device._split_gain.
    def _set_rx_rf_gain(self, gain, channel=0):
        self._set_amp("rx", gain)
    def _set_rx_if_gain(self, gain, channel=0):
        self.device.set_rx_if_gain(int(gain))
    def _set_rx_bb_gain(self, gain, channel=0):
        self.device.set_rx_bb_gain(int(gain))

    def _set_tx_rf_gain(self, gain, channel=0):
        self._set_amp("tx", gain)
    def _set_tx_if_gain(self, gain, channel=0):
        self.device.set_tx_if_gain(int(gain))

    # One switch amplifies in both directions: each keeps its own setting, applied when it streams
    def _set_amp(self, direction, gain):
        self._amp[direction] = bool(gain)
        if not self.state["tx" if direction == "rx" else "rx"]:   # else it is the streaming direction's
            self._switch_amp(direction, gain)

    def _switch_amp(self, direction, on):
        (self.device.set_rx_rf_gain if direction == "rx" else self.device.set_tx_rf_gain)(bool(on))

    def _set_bias_t(self, bias):
        self.device.set_antenna_enable(bool(bias))

    # --- generic controls --- #
    def _tx_unsent(self, written):
        return self.TX_IN_FLIGHT   # however little was written, it waits behind the transfers of silence already queued

    def _capabilities(self, caps):
        caps.retune_samples = settings.stream.RX_TRANSFER_BYTES // 2   # what a client sees before a stream starts
        filters = [Range(bw, bw) for bw in BASEBAND_FILTERS]
        caps.bandwidths = {"rx": filters, "tx": list(filters)}
        try:
            caps.info["part_id"], caps.info["serial"] = self.device.board_partid_serialno_read()
        except Exception:
            pass
        for key, read in (("board_id", "board_id_read"), ("firmware", "version_string_read")):
            try:
                caps.info[key] = getattr(self.device, read)()
            except Exception:
                pass
        return caps

    def _set_bandwidth(self, direction, bandwidth, channel=0):
        # One baseband filter serves both directions
        self.device.set_baseband_filter_bandwidth(int(bandwidth))
        self._filter = int(bandwidth)
        return bandwidth


    # --- transmit --- #
    # HackRF is half-duplex: one synthesizer and one data path, so it receives or transmits, never both at once.
    def _set_transfers(self, direction):
        """The USB transfers of the stream about to start (`settings.stream`), and what depends on them: the samples one
        holds are what a retune leaves from before it, and the transmit queue is that many deep (and one of the radio's own)"""
        count = settings.stream.RX_TRANSFERS if direction == "rx" else settings.stream.TX_TRANSFERS
        size = settings.stream.RX_TRANSFER_BYTES if direction == "rx" else settings.stream.TX_TRANSFER_BYTES
        self.device.set_transfer(count, size)
        if direction == "rx":
            self.caps.retune_samples = size // 2
        else:
            self.TX_IN_FLIGHT = (count + 1) * (size // 2)

    def _start_rx(self):
        if self.state["tx"]:
            raise err.Busy(f"{type(self).NAME} is half-duplex: stop_tx() before start_rx()")
        self._set_transfers("rx")
        self._switch_amp("rx", self._amp["rx"])
        super()._start_rx()
        self._starting = True

    def _start_tx(self):
        if self.state["rx"]:
            raise err.Busy(f"{type(self).NAME} is half-duplex: stop_rx() before start_tx()")
        self._set_transfers("tx")
        self._switch_amp("tx", self._amp["tx"])
        super()._start_tx()
