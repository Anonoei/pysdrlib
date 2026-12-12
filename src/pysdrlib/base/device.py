"""The device-agnostic interface every SDR presents

Lifecycle and tuning (`open`, `initialize`, `set_rx_freq`, `set_rx_sample_rate`, `start_rx`...), reading (`read`, `stream`,
`get_samples`), and the controls a device may have, discovered through `caps` (see `pysdrlib.base.caps`):

    sdr = pysdrlib.device("rtl_sdr"); sdr.open()
    sdr.caps.gains["rx"]                     # the device's own gain stages
    sdr.set_rx_gain(0.5)                     # gain as a fraction of this device's range: the same call on every radio
    sdr.set_rx_gain(units.dB(30))            # ... or in dB (split by the device), "auto", or one stage, set_rx_gain_db(12, "IF")
    sdr.set_rx_bandwidth(1.5e6)              # analog filter, when the device has one
    sdr.set_freq_correction(14.8)            # ppm error of the device's reference
    sdr.set_setting("dither", True)          # anything else the device has (caps.settings)
    with sdr.stream(65536, meta=True) as s:
        for x, m in s: ...                   # m: RxMeta (sample index, gaps, retunes inside the block)

Every control takes `channel=0`, and what differs by direction has `set_rx_*` and `set_tx_*`. `caps.channels` has the
channel counts and `caps.shared` what one setting changes (a frequency may be one channel's, shared by a direction's
channels, or the whole device's). A multi-channel device streams several channels together:

    sdr.start_rx(channels=(0, 1)); x = sdr.read(65536, channel=(0, 1))     # (2, 65536), the same instants
    sdr.start_tx(channels=(0, 1)); sdr.write(np.stack((a, b)))              # sent sample for sample together

A device that lacks a control raises `err.NotSupported`. A frequency out of range, or a transmit rate out of range,
raises `err.InvalidValue`: the radio is never put somewhere else. Other values out of range (gain, receive rate, filter)
are clamped with a warning, or raise too with `strict = True`.
"""
import contextlib
import dataclasses
import math
import inspect
import time
from types import MappingProxyType
from collections.abc import Sequence
from typing import Any, Literal, overload

import numpy as np
from numpy.typing import NDArray

from .. import logger
from .. import warn
from .. import err
from .. import units
from . import caps as _caps
from . import capture as _capture
from . import gain as _gain
from . import lifetime
from . import station as _station
from . import track as _track
from . import usb as _usb
from . import settings
from .rxstate import RxState, joined, offset_of, realigned
from .stream import RxContext, RxMeta, RxStream, ShortRead, StreamChanges, check_on_drop, gap_check
from .tx import TxState

def _stage_setter(cls, direction, stage, spec, name):
    hook = f"_set_{direction}_{stage.lower()}_gain"

    def setter(self, gain=None, channel=0):
        apply = getattr(self, hook, None)
        if apply is None:
            raise NotImplementedError(f"{type(self).__name__} declares a {direction.upper()} {stage} gain stage but has no {hook}")
        self._ensure_open(name)
        self._check_channel(direction, channel)
        return self._set_gain_stage(direction, stage, gain, apply, channel)

    steps = f" in {spec.step} dB steps" if spec.step else ""
    default = f" (default {spec.default})" if spec.default is not None else ""
    setter.__name__ = name
    setter.__qualname__ = f"{cls.__qualname__}.{name}"
    setter.__doc__ = f"{direction.upper()} {stage} gain [dB], {spec.min}-{spec.max}{steps}{default}. None: the default. `channel`: which channel's. Returns the gain set"
    _gain.GENERATED_SETTERS.add(setter)
    return setter

class Device:
    """The interface every driver implements. Use `pysdrlib.open` or `pysdrlib.device` to get one; see the module
    docs (`pysdrlib.base.device`) for an overview.

    Class attributes a driver sets: `NAME`, `CAPS` (its limits and gain stages, `pysdrlib.base.caps`), `CAN_TRANSMIT`, `DUPLEX`
    (receive and transmit at once) and `SAMPLE_FORMAT` (the layout of the samples the hardware delivers).
    """
    NAME = "pysdrlib Device"
    CAPS: _caps.Capabilities = None # type: ignore
    CAN_TRANSMIT = False
    DUPLEX = False
    SAMPLE_FORMAT = None # convert.SampleFormat of the raw stream the driver delivers (None: driver converts itself)
    USB_IDS = None        # ((what, vendor, product pattern), ...) of a USB radio (None: its `_ext` module's `UDEV`)
    USB_BYTES = None      # bytes a sample of one channel takes over USB (None: as SAMPLE_FORMAT has it); see `_usb_most`
    TUNE_AT_OPEN = False  # a hardware driver: `open` puts the reported rate and frequency on the radio
    RX_ORDERABLE = True   # whether several channels can be asked for in any order (`set_rx_order`)
    START_STAYS_QUEUED = False   # a timed start stopped before its time stays in the radio: the next stream waits for it
    RETUNE_SETTLE = 0.0  # seconds after a retune the hardware may still be settling
    RETUNE_SAMPLES = 0   # samples from before a retune that may still arrive after it (in-flight transfers)
    TX_IN_FLIGHT = 0     # transmit samples the vendor library and USB can still hold once the queue is empty
    TX_TAIL_SECONDS = 0.0   # and what `stop_tx(drain=True)` waits beyond them
    SETTINGS: dict = {}  # {name: caps.Setting}: the device's own controls, see `set_setting`
    GAIN_RESERVE: dict = {}  # {"rx"/"tx": (stage, ...)}: stages a total gain uses only when the others can't reach it
    GAIN_BALANCE = "range"   # how a total is shared: "range" (each stage the same fraction of its range) or "db" (equal dB)

    # What a server offers its clients of this driver (pysdrlib.remote)
    REMOTE_METHODS: tuple = ()    # the driver's own public methods a client may call, beyond the generic ones, its stage
                                  # gain setters and its settings' methods (which a server finds by itself)
    # The arguments a *client* may pass to the constructor and to `open`. Read from the driver's own class only, never
    # inherited: they can name hosts, files and device strings, so none are allowed unless this class says so (or the
    # server's operator does, `pysdrlib server --allow-arg`)
    CLIENT_INIT_ARGS: tuple = ()
    CLIENT_OPEN_ARGS: tuple = ()

    # Set by a remote device (pysdrlib.remote.RemoteDevice); these defaults let a caller read them from any device
    id: str | None = None        # the device's id on its server ("<driver>-0"); None for a local device
    granted: dict | None = None  # what the radio a server chose can do, nearest to what was asked; None when not chosen
    attached: bool = False       # opened as a device a server hosted already (by its id), as someone else set it
    wire: str | None = None      # the sample format of the stream from a server; None for a local device
    dropped_blocks: int = 0      # blocks of a server's stream lost on the way here
    file: Any = None             # the recording the device plays (the `file` driver: a `File`); None: not one

    @property
    def is_controller(self) -> bool:
        """Whether this handle may change settings: always for a local device; a remote one may be a viewer"""
        return True

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        cls._make_stage_setters()

    @classmethod
    def _make_stage_setters(cls):
        """Give the class a `set_<rx|tx>_<stage>_gain(gain=None)` for each gain stage its CAPS declares (TX only if it
        can transmit), unless it defines one itself (to say more than the config can). Each applies the stage through the
        driver's `_set_<rx|tx>_<stage>_gain(gain, channel=0)` hook, so a driver writes the hardware call and nothing else"""
        if cls.CAPS is None:
            return
        for direction in _caps.DIRECTIONS:
            if direction == "tx" and not cls.CAN_TRANSMIT:
                continue
            for stage, spec in cls.CAPS.gains[direction].items():
                name = f"set_{direction}_{stage.lower()}_gain"
                if name in dir(cls):
                    mine = getattr(cls, name)
                    if not (inspect.isfunction(mine) and mine in _gain.GENERATED_SETTERS):
                        continue
                setattr(cls, name, _stage_setter(cls, direction, stage, spec, name))

    def __init__(self):
        self.log = logger.new(f"device.{type(self).__name__}")
        self.device: Any = None   # the driver's handle (an extension's device), None until `open`
        self._init_generic(type(self).CAPS.default_freq, type(self).CAPS.default_rate) # type: ignore

    def _init_generic(self, freq=None, rate=None):
        """State of the generic controls (also for subclasses that don't call Device.__init__). freq, rate: what the
        device is at before anything is set"""
        self._state = {"open": False, "rx": False, "tx": False}
        self._state_view = MappingProxyType(self._state)
        self._now_freq = freq       # the receive frequency (channel 0) and rate now: `_rx_freq`, `_rx_rate`
        self._now_rate = rate
        self._rate_moved = None     # the receive rate a tuning hook recorded itself (`_record_tuning`)
        self.strict = False         # out-of-range values raise err.InvalidValue instead of being clamped
        self.dc_correction = False  # remove the DC offset (a slow running mean) from what `read` returns
        self.spectrum_inversion = False   # put a mirrored spectrum right: conjugate what `read` returns of such a channel
        self._ppm = 0.0
        self._ppm_accuracy = None   # how well _ppm is known [ppm] (None: not known)
        self._level_cal = {}        # rx channel -> level calibration (see set_level_calibration)
        self._gain_values = {}      # (direction, channel) -> {stage: gain}
        self._gain_mode = {}        # (direction, channel) -> mode
        self._bandwidth = {}        # (direction, channel) -> Hz
        self._antenna = {}          # (direction, channel) -> name
        self._port_found = {}       # (direction, channel) -> the port the radio was on before any was selected
        self._rx_at = None          # in `_start_rx`: the device time the stream is to start at (`start_rx(at=)`)
        self._queued_start = 0.0    # (monotonic) until when a timed start stays queued in the radio (`START_STAYS_QUEUED`)
        self._antenna_chosen = set()   # (direction, channel) whose port the program chose: not picked by frequency
        self._notched = False       # notches are in the driver
        self._digital_db = 0.0      # [dB] the gain after the radio, in software (`set_rx_digital_gain`)
        self._notches = []          # [(frequency over the air, width)] taken out of the stream (`add_rx_notch`)
        self._rx_offset = 0.0       # [Hz] the receive stream is centred above the frequency the hardware is tuned to (`set_rx_offset`)
        self._tuning = {}           # (kind "freq"/"rate", direction, channel) -> value set (nominal)
        self._clock_source = None
        self._settings = {}         # (name, channel) -> value
        self._chains = None   # chains given with set_chains (None: the driver's own, or a server's frontends file)
        self._ports = None   # {name: caps.Port} given with set_ports (None: none named)
        self._description = None   # given with set_description (or a server's frontends file)
        self._info = {}       # set_station
        self._tx_disabled = False   # disable_tx
        self._level_table = []   # set_level_table (`station.LevelPoint`s)
        self._rx_order = None   # the order the hardware is asked for several channels in (see set_rx_order)
        self._caps = None
        self._caps_open = False
        self._usb_speed = None      # the USB link's Mbit/s, once known (`base.usb`)
        self._trackers = {}         # channel -> `track.Tracker` (gain mode "track" or "track-snr")
        self._tracking = False      # a tracker's search is under way (its reads aren't looked at)
        self._usb_warned = set()    # (rate, channels) the link was said to be too slow for
        self._rx_channels = (0,)    # what the receive stream carries (slot k: the k-th of them)
        self._tx_channels = (0,)
        self._txstate = TxState()
        self._gain_busy = False     # a gain call is under way: it marks the stream once, not once for each stage
        self._rxstate = RxState()

    @property
    def state(self):
        """{"open", "rx", "tx"}: whether the device is open, receiving, transmitting (read-only)"""
        return self._state_view

    @property
    def stall_timeout(self):
        """Seconds without progress before a stream is taken to have stalled (err.StreamStalled); None disables. Here,
        for `write`: a device that watches its receive stream has its own default for both"""
        return self._stall_given[0] if self._stall_given else settings.tx.STALL
    @stall_timeout.setter
    def stall_timeout(self, seconds):
        self._stall_given = (seconds,)
    _stall_given: tuple = ()

    @property
    def stats(self):
        """The receive stream's counts since `start_rx` (`StreamStats`), where the device keeps them; None otherwise"""
        return None

    def __str__(self):
        return f"{type(self).__name__}: {self._state}"

    @classmethod
    def find(cls, **kwargs) -> list:
        """[DeviceInfo] of the units of this driver that are attached, for `pysdrlib.find`. A driver that can list them
        overrides it (it must not open a radio, and takes `addresses` and/or `timeout` if it can look at a network:
        see `pysdrlib.find`); by default there are none to list, and `pysdrlib.open(name, ...)` is how it is opened"""
        return []

    def open(self, *args, **kwargs):
        """Connect to device. serial=...: the unit with this serial number (where the driver can choose). ddc=False: no
        software DDC for receive rates the hardware can't make (`NativeDevice.ddc`)"""
        if self._state["open"]:
            self.log.warning("Device is already open!")
            return
        ddc = kwargs.pop("ddc", None)
        if ddc is not None:
            if not isinstance(getattr(type(self), "ddc", None), property):
                raise err.NotSupported(f"{type(self).NAME} has no software DDC to turn on or off")
            self.ddc = ddc
        if "serial" in kwargs:
            kwargs["serial_number"] = kwargs.pop("serial")
        self.log.trace("open(args:%s, kwargs:%s)", args, kwargs)
        self.device = self._open(*args, **kwargs)
        self._state["open"] = True
        self._caps = None
        self._port_found = {}
        self._queued_start = 0.0   # (a radio opened has nothing queued)
        lifetime.opened(self)
        try:
            self._select_as_reported()
            if type(self).TUNE_AT_OPEN:
                self._tune_as_reported()
        except BaseException:
            self.close()
            raise
    def _select_as_reported(self):
        """Select on a radio just opened the antennas and stream channels this object had selected before it was closed
        (none, the first time), as `get_rx_antenna`, `rx_channels` and `rx_ports` go on saying. One this radio can't take
        is forgotten, with a warning, as is a receive order for another number of channels"""
        if self._rx_order is not None and len(self._rx_order) != (self.caps.channels.get("rx") or 1):
            self.log.warning("the receive order set before, %s, is for another number of channels", self._rx_order)
            self._rx_order = None
        for (d, ch), name in list(self._antenna.items()):
            try:
                self._direction(d, ch)
                if name not in self.caps.antennas[d]:
                    raise err.InvalidValue(f"no {d} antenna {name!r}")
                self._set_antenna(d, name, channel=ch)
            except Exception as exc:
                del self._antenna[(d, ch)]
                self.log.warning("the %s antenna %r selected before on channel %s can't be: %s", d, name, ch, exc)
        for d in _caps.DIRECTIONS:
            chs = self._rx_channels if d == "rx" else self._tx_channels
            if chs == (0,):
                continue
            try:
                self._channel_list(d, chs)
                self._set_rx_channels(self._hardware_rx_channels(chs)) if d == "rx" else self._set_tx_channels(chs)
            except Exception as exc:
                setattr(self, f"_{d}_channels", (0,))
                self.log.warning("the %s channels streamed before, %s, can't be: %s", d, chs, exc)

    def _tune_as_reported(self):
        """Put the receive rate and frequencies `get_rx_*` report on a radio just opened (`TUNE_AT_OPEN`): it powers on
        with its own, and a stream started without tuning must get what is reported"""
        self._tune_rate(self.get_rx_sample_rate(), "rx", 0, False)
        for ch in range(self.caps.channels.get("rx") or 1):   # (held to this unit's range: not a value anyone asked for)
            self._tune_freq(self.get_rx_freq(ch), "rx", ch, False)
    def initialize(self, freq=None, rate=None, rx_gain=None, tx_gain=None):
        """Tune the receiver (and the transmitter, where it has its own synthesizer) to `freq` and `rate`, and set the gains.
        Each gain is what `set_rx_gain` takes (a fraction, `units.dB(30)` or, to receive, "auto"), None (the defaults), or
        a dict of stages, `{"IF": units.dB(16), "BB": 0.5}` (see `rx_gain_stages()`; a stage not named keeps the device's).
        Returns channel 0's `get_rx_context()`: the frequency, rate, gains and port in effect"""
        self.log.trace("initialize(freq=%s, rate=%s, rx_gain=%s, tx_gain=%s)", freq, rate, rx_gain, tx_gain)
        self._ensure_open("initialize")
        freq = self.set_rx_freq(freq)
        rate = self.set_rx_sample_rate(rate)
        can_tx = type(self).CAN_TRANSMIT and bool(self.caps.channels.get("tx"))   # (this unit, as opened, may not)
        if can_tx and self.caps.shared.get("freq") != "device":   # a transmitter of its own
            self._tune_freq(freq, "tx", 0, False)   # (held: its chain may not reach where the receiver's does)
        if can_tx and self.caps.shared.get("rate") != "device":
            # (a receive rate made by a DDC may be below any the transmitter has, which has no DDC: it runs at the lowest)
            low = min((r.lo for r in self.caps.rates), default=rate) if self.caps.rx_rates else rate
            self._tune_rate(max(rate, low), "tx", 0, False)
        auto = isinstance(rx_gain, str) and rx_gain in _capture.AUTO   # measured once the radio is set up
        self._initial_gain("rx", None if auto else rx_gain)
        if can_tx:
            self._initial_gain("tx", tx_gain)
        if auto:
            self.find_gain(goal=_capture.AUTO[rx_gain])
        return self.get_rx_context()

    def _initial_gain(self, d, gain):
        """Set a direction's gain from initialize's argument"""
        if isinstance(gain, dict):
            for stage, value in gain.items():
                self._set_gain(value, d, stage, 0, False)
        else:
            self._set_gain(gain, d, None, 0, False)

    def close(self):
        """Disconnect from device, stopping what is streaming first"""
        self.log.trace("close()")
        self._ensure_open("close")
        for direction, stop in (("rx", self.stop_rx), ("tx", self.stop_tx)):
            if self.state[direction]:
                try:
                    stop()
                except Exception as exc:   # (a device that is gone must still close)
                    self.log.warning("close: stop_%s failed: %s", direction, exc)
        self._close()
        self._state.update(open=False, rx=False, tx=False)
        self._caps = None
        lifetime.closed(self)

    def __enter__(self):
        if not self._state["open"]:   # `with pysdrlib.open(...) as sdr` is open already
            self.open()
        return self
    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._state["open"]:   # (closed inside the block: raising here would replace what the block raised)
            self.close()

    def start_rx(self, channels=None, ports=None, at=None):
        """Start receiving. channels: which to stream together (default: the last ones, at first channel 0);
        `read(..., channel=...)` reads them. ports: or the named connectors to receive on (`set_ports`), a name or
        several: their antennas are selected and their channels streamed in that order (`read(..., port=...)`). at: the
        device time (`get_time`) of the first sample, where the radio can (`caps.timed_start`; give it a second or two:
        radios sharing a clock and PPS, started at one time, receive the same instants). Reads wait for it, so their
        `timeout` has to cover it. A USRP can't cancel one: after a `stop_rx` before its time, the next stream starts only
        then (a new `at` before it raises `err.Busy`; closing the device clears it). While receiving it changes nothing (a warning); asking for other ports than the stream's then raises
        `err.InvalidValue`: `stop_rx` first"""
        if self._state["rx"]:
            self._refuse_other_ports("rx", ports, channels)
            self.log.warning("Device is already receiving!")
            return
        self.log.trace("start_rx(%s, ports=%s, at=%s)", channels, ports, at)
        self._ensure_open("start_rx")
        if at is not None:
            if not self.caps.timed_start:
                raise err.NotSupported(f"{type(self).NAME} can't start receiving at a time")
            at, now = float(at), self.get_time()
            self._finite(at, "start_rx: at")
            if not at > now:
                raise err.InvalidValue(f"start_rx: at={at:.3f} is not after the device's time now, {now:.3f}")
        found = []
        if ports is not None:
            found = self._resolve_ports("rx", ports, channels)
            channels = tuple(p.channel for _, p in found)
        if channels is not None:
            chs = self._channel_list("rx", channels)
            if chs != (0,) or self._rx_channels != (0,):
                self._set_rx_channels(self._hardware_rx_channels(chs))
            self._rx_channels = chs
        self._select_antennas("rx", found)   # after the channels: a driver that refuses those has had nothing switched
        self._rxstate.reset()
        for ch in self._rx_channels:   # what the stream starts at: a block from before a later change keeps saying so
            d = self._direction("rx", ch)
            self._rxstate.starts_at("freq", ch, self._tuning.get(("freq", d, ch), self._now_freq))
            self._rxstate.starts_at("rate", ch, self._tuning.get(("rate", d, ch), self._now_rate))
        self._usb_check(self.get_rx_sample_rate(self._rx_channels[0]), len(self._rx_channels))
        for tracker in self._trackers.values():   # (a new stream: searched again at its first read)
            tracker.started = False
        self._rx_at = at
        try:
            self._start_rx()
        finally:
            self._rx_at = None
        self._state["rx"] = True
    @property
    def rx_channels(self):
        """The channels the receive stream carries"""
        return self._rx_channels
    @property
    def tx_channels(self):
        """The channels the transmit stream carries"""
        return self._tx_channels
    def stop_rx(self):
        """Stop receiving"""
        if not self._state["rx"]:
            self.log.warning("Device isn't receiving!")
            return
        self.log.trace("stop_rx()")
        self._ensure_open("stop_rx")
        self._stop_rx()
        self._state["rx"] = False
    def get_samples(self, timeout=0.0) -> np.ndarray:
        """The low-level call: whatever has arrived since the last call (any number, possibly none). Waits up to `timeout`
        seconds for the first samples (default: not at all). Most
        code wants `read` (an exact count, waiting for it, with the stream's metadata) or `stream` (blocks until you stop)"""
        # self.log.trace("get_samples()")
        self._ensure_open("get_samples")
        if timeout > 0:
            self._rx_wait(1, timeout)
        x, first = self._rx_take_all()
        if len(x):   # handed out: the next `read` follows on, rather than reporting them lost
            self._rxstate.handed_out(self._rx_channels[0], first + len(x))
        return x

    def start_tx(self, channels=None, ports=None):
        """Start transmitting (then `write`). channels: which to transmit together (default: the last ones, at first 0).
        ports: or the named connectors to transmit on, as `start_rx` takes"""
        if self._state["tx"]:
            self._refuse_other_ports("tx", ports, channels)
            self.log.warning("Device is already transmitting!")
            return
        self.log.trace("start_tx(%s)", channels)
        self._ensure_open("start_tx")
        if not self.caps.channels.get("tx"):
            raise err.NotSupported(f"{type(self).NAME} can't transmit")
        found = []
        if ports is not None:
            found = self._resolve_ports("tx", ports, channels)
            channels = tuple(p.channel for _, p in found)
        if channels is not None:
            chs = self._channel_list("tx", channels)
            if chs != (0,) or self._tx_channels != (0,):
                self._set_tx_channels(chs)
            self._tx_channels = chs
        self._select_antennas("tx", found)
        self._txstate.restart()
        self._start_tx()
        self._state["tx"] = True
    def stop_tx(self, drain=False):
        """Stop transmitting, at once: what `write` queued and the radio hasn't sent yet is dropped (up to a quarter of a
        second of it, more over a server), as `close` drops it. drain: first wait until all of it has been transmitted, so
        that a burst goes out whole (`err.StreamStalled` if the radio stops taking it; it is stopped either way)"""
        if not self._state["tx"]:
            self.log.warning("Device isn't transmitting!")
            return
        self.log.trace("stop_tx(drain=%s)", drain)
        self._ensure_open("stop_tx")
        self._txstate.restart()   # first: a `write` another thread is in ends, not waiting on a queue that is stopping
        try:
            if drain:
                self._tx_drain()
        finally:   # (also on Ctrl-C while waiting)
            self._stop_tx()
            self._state["tx"] = False

    # ------------------------------------------------------------------ tuning
    def set_rx_sample_rate(self, rate=None, channel=0, flush=False):
        """Set the receive sample rate (the nominal one: a frequency correction is applied to what the hardware is asked
        for). What else changes with it: `caps.shared["rate"]` (a device with one clock for both directions sets both).
        flush: while receiving, discard the samples from before the change. A rate beyond what the radio makes is held to
        it with a warning (`strict`: raises). Returns the rate in effect"""
        return self._tune_rate(rate, "rx", channel, flush)
    def set_tx_sample_rate(self, rate=None, channel=0):
        """Set the transmit sample rate (see `set_rx_sample_rate`). A rate beyond `caps.rates` raises `err.InvalidValue`
        (a waveform sent at another rate is another signal): there is no DDC to transmit through. Raises
        `err.NotSupported` on a receiver"""
        return self._tune_rate(rate, "tx", channel, False, refuse=True)
    def get_rx_sample_rate(self, channel=0):
        """Receive sample rate [Hz] last set for this channel"""
        return self._tuning.get(("rate", self._direction("rx", channel), channel), self._now_rate)
    def get_tx_sample_rate(self, channel=0):
        """Transmit sample rate [Hz] last set for this channel (None: never set)"""
        return self._tuning.get(("rate", self._direction("tx", channel), channel))

    def set_rx_freq(self, freq=None, channel=0, flush=False):
        """Set the receive center frequency (corrected by `set_freq_correction`). What else moves with it:
        `caps.shared["freq"]` (channels sharing a synthesizer, or both directions on a device with one).
        flush: while receiving, discard what was received before the change and the device's settling time
        after it (`caps.retune_settle`), so the next `read` is all at the new frequency. Returns the frequency.
        A frequency the radio can't tune (`caps.freq`, through its chain) raises `err.InvalidValue`: nothing is moved"""
        return self._tune_freq(freq, "rx", channel, flush, refuse=True)
    def set_tx_freq(self, freq=None, channel=0):
        """Set the transmit center frequency (see `set_rx_freq`). Raises `err.NotSupported` on a receiver"""
        return self._tune_freq(freq, "tx", channel, False, refuse=True)
    def get_rx_inverted(self, channel=0):
        """Whether the receive spectrum comes mirrored, from a converter whose LO is above the signal (see `caps.Chain`):
        flip it (`samples[::-1]` of the spectrum, or conjugate the samples) to read it the right way round, or
        set `spectrum_inversion = True` and `read` conjugates them (and `get_rx_context` says so: `undone`)"""
        chain = self._chain("rx", channel)
        return bool(chain and chain.invert)
    def get_rx_context(self, channel=0):
        """How this channel's samples are received, for a recording to keep (`RxContext`): the frequency over the air and
        the rate, the chain (its LO, whether it inverts), the reference correction and clock source, gains, antenna port"""
        serial = self.caps.info.get("serial")
        cal = self.get_level_calibration(channel)
        held = cal is not None and cal["holds"]
        return self._inversion_put_right(RxContext(freq=self.get_rx_freq(channel), rate=self.get_rx_sample_rate(channel), chain=self._chain("rx", channel),
                         ppm=self.get_freq_correction(channel), ppm_accuracy=self.get_freq_correction_accuracy(channel), clock_source=self._clock_source, gains=self.get_rx_gains_db(channel),
                         level_offset=cal["offset_db"] if held else None, level_accuracy=cal["accuracy"] if held else None,
                         port=self.get_rx_antenna(channel), hw=f"{type(self).NAME}" + (f" {serial}" if serial else "")))

    def _inversion_put_right(self, context):
        """`context`, saying its samples were put right (`undone`) where `spectrum_inversion` conjugates what `read` returns"""
        return dataclasses.replace(context, undone=True) if self.spectrum_inversion and context.inverted else context

    def set_level_calibration(self, offset_db, accuracy=None, span=None, channel=0):
        """What a level in these samples is at the antenna port: dBm = dBFS + `offset_db`, where dBFS has full scale at
        |x| = 1 in the complex64 samples `read` returns. Measured at, and holding for, the receive gains (and gain mode)
        and frequency current now: `get_rx_context` carries it (`level_offset`, `level_accuracy`) while the gains are
        unchanged and the frequency is within `span`, and says None otherwise. accuracy: a standard error [dB] (None:
        not known). span: the width [Hz] centred on the frequency now that it holds over (None: the sample rate now, the
        band it was measured in). offset_db None: forget it. Returns `get_level_calibration`"""
        self._ensure_open("set_level_calibration")
        self._check_channel("rx", channel)
        if offset_db is None:
            self._level_cal.pop(channel, None)
            return None
        if accuracy is not None and not accuracy >= 0:
            raise ValueError(f"accuracy is a standard error in dB (>= 0), not {accuracy!r}")
        if span is None:
            span = self.get_rx_sample_rate(channel)
        if span is None or not span > 0:
            raise ValueError(f"span is a width in Hz (> 0), not {span!r}: give one, or set a sample rate first")
        self._level_cal[channel] = {"offset_db": float(offset_db), "accuracy": None if accuracy is None else float(accuracy),
                                    "freq": float(self.get_rx_freq(channel)), "span": float(span),
                                    "gains": self._level_gains(channel)}
        return self.get_level_calibration(channel)
    def get_level_calibration(self, channel=0):
        """The level calibration given to `set_level_calibration` (None: none): {"offset_db", "accuracy", "freq", "span",
        "gains", "gain_mode", "holds"}, where freq, span, gains and gain_mode are what it was made at, and holds says whether the gains and
        frequency now are still those"""
        cal = self._level_cal.get(channel)
        freq = self.get_rx_freq(channel)
        if cal is not None:
            holds = cal["gains"] == self._level_gains(channel) and freq is not None and abs(freq - cal["freq"]) <= cal["span"] / 2
            cal = {**cal, "gains": dict(cal["gains"]["db"]), "gain_mode": cal["gains"]["mode"], "holds": bool(holds)}
            if holds:
                return cal
        return self._level_point(channel, freq) or cal

    def _level_point(self, channel, freq):
        """The point of `set_level_table` that holds now (the nearest in frequency), as `get_level_calibration` gives one"""
        if not self._level_table or self.get_rx_gain_mode(channel) != "manual":
            return None
        stages, port = self.get_rx_gains_db(channel), self.get_rx_antenna(channel)
        fits = [p for p in self._level_table if p.fits(channel, freq, stages, port)]
        if not fits:
            return None
        best = min(fits, key=lambda p: abs(p.freq - freq))
        return {"offset_db": best.offset_db, "accuracy": best.accuracy, "freq": best.freq, "span": best.span,
                "gains": dict(stages), "gain_mode": "manual", "holds": True}
    def _level_gains(self, channel):
        """The receive gain state a level calibration is made at: each stage's dB, and the gain mode"""
        return {"db": {str(k): float(v) for k, v in self.get_rx_gains_db(channel).items()},
                "mode": self.get_rx_gain_mode(channel), "digital": self._digital_db}
    def get_rx_freq(self, channel=0):
        """Receive center frequency [Hz] last set for this channel (over the air, whatever converter is on the radio)"""
        return self._tuning.get(("freq", self._direction("rx", channel), channel), self._now_freq)
    def set_rx_digital_gain(self, db, channel=0):
        """A gain in software, after the radio (and its DDC): the samples `read` returns are `db` louder (negative: quieter).
        Free, and in float: it adds no noise, but the radio's own gain is what sets its noise figure and overload
        (`find_gain` is about that), and samples scaled past 1 are no longer full scale. A level calibration is for the
        digital gain it was made at. Takes effect from the next transfer. Returns it"""
        self._ensure_open("set_rx_digital_gain")
        self._check_channel("rx", channel)
        db = float(db)
        if not -120 <= db <= 120:
            raise err.InvalidValue(f"the digital gain is -120 to 120 dB, not {db:g}")
        self._set_rx_digital_gain(10 ** (db / 20))
        self._digital_db = db
        return db
    def get_rx_digital_gain(self, channel=0):
        """The software gain after the radio [dB] (`set_rx_digital_gain`; default 0)"""
        self._check_channel("rx", channel)
        return self._digital_db
    def _set_rx_digital_gain(self, linear):
        raise err.NotSupported(f"{type(self).NAME} has no software gain")

    def add_rx_notch(self, freq, width=10e3):
        """Take a signal out of the receive stream, before anything decimates it: a notch `width` Hz wide (-3 dB) at `freq` [Hz,
        over the air]. For a strong one at a known frequency (a pager, a broadcast carrier) that would otherwise take the
        converter's range or leak into the band. It stays at that frequency when the radio is retuned (and is off while it
        is outside the stream's band). About 6 ns of the driver's thread for each sample of each notch (a third of a core at 60 MS/s), so keep
        them few; the stream's own `overload` (`RxMeta`) still counts what the converter had. Returns the notches
        (`get_rx_notches`). `err.NotSupported`: a radio whose samples are not made here"""
        self._ensure_open("add_rx_notch")
        freq, width = float(freq), float(width)
        if not (math.isfinite(freq) and math.isfinite(width) and width > 0):
            raise err.InvalidValue(f"a notch's frequency and width are finite, the width more than 0 Hz, not {freq:g} and {width:g}")
        before = list(self._notches)
        self._notches = [n for n in self._notches if n[0] != freq] + [(freq, width)]
        try:
            self._refresh_notches()
        except BaseException:
            self._notches = before
            raise
        return self.get_rx_notches()
    def remove_rx_notch(self, freq):
        """Take the notch at `freq` [Hz] away (none there: nothing happens). Returns the notches"""
        self._ensure_open("remove_rx_notch")
        self._notches = [n for n in self._notches if n[0] != float(freq)]
        self._refresh_notches()
        return self.get_rx_notches()
    def get_rx_notches(self):
        """The notches: [(frequency over the air [Hz], width [Hz])]"""
        return list(self._notches)
    def _refresh_notches(self):
        """The notches as offsets from the stream's centre, for the driver: after they, the radio's tuning or its rate change"""
        if not self._state["open"] or (not self._notches and not self._notched):
            return
        centre = self.get_rx_freq(0) - self._rx_offset   # (over the air: what the radio is tuned to)
        sign = -1.0 if self.get_rx_inverted(0) else 1.0
        self._set_rx_notches([(sign * (f - centre), w) for f, w in self._notches], float(self._rx_rate))
        self._notched = bool(self._notches)
    def _set_rx_notches(self, notches, rate):
        raise err.NotSupported(f"{type(self).NAME} has no notches")

    def set_rx_offset(self, hz, channel=0, flush=False):
        """Centre the receive stream `hz` above (below, if negative) the frequency the hardware is tuned to, by the software
        DDC: at once, with no retune of the radio, so no gap and no wait for its synthesizer. `get_rx_freq` follows (the
        centre of what you receive), and `set_rx_freq(f)` goes on putting the stream's centre at `f`, tuning the radio
        to `f - offset`. Tune with the radio for a far move, and with this for the rest of the band it captures:

            sdr.set_rx_sample_rate(250e3)                  # a DDC makes it from the hardware's 2 MS/s or more
            sdr.set_rx_freq(100e6)
            sdr.set_rx_offset(300e3)                       # now at 100.3 MHz; the radio has not moved
            sdr.set_rx_offset(sdr.get_rx_offset() - 50e3)  # a step down: 100.25 MHz

        It needs a DDC making the rate, with the hardware's band to move in: the offset is at most 40% of the hardware's
        rate less half the stream's (`get_rx_offset_range`); beyond it, or when a rate change leaves none, it is held to
        that, with a warning. The same offset for every channel. A spectrum a converter mirrors (`get_rx_inverted`) is
        shifted the right way over the air. Returns the offset set. `err.NotSupported`: no DDC (`ddc`, the RX-888's
        own tunes digitally already)"""
        self._ensure_open("set_rx_offset")
        self._check_channel("rx", channel)
        limit = self._rx_offset_limit()
        if limit is None:
            raise err.NotSupported(f"{type(self).NAME} has no software DDC to offset the stream with (see `ddc`)")
        hz = float(hz)
        if not math.isfinite(hz):
            raise err.InvalidValue(f"the offset is a frequency in Hz, not {hz:g}")
        if abs(hz) > limit + 1e-6:
            held = math.copysign(limit, hz)
            self._invalid(f"offset {hz:,.0f} Hz is more than the DDC at this rate allows, ±{limit:,.0f}: using {held:,.0f}")
            hz = held
        self._apply_rx_offset(hz, flush)
        return hz
    def get_rx_offset(self, channel=0):
        """How far above the frequency the hardware is tuned to the receive stream is centred [Hz]: `set_rx_offset`'s"""
        self._check_channel("rx", channel)
        return self._rx_offset
    def get_rx_offset_range(self, channel=0):
        """The least and greatest `set_rx_offset` now allows [Hz] (0, 0 where the rate has no DDC), or None: not supported"""
        self._check_channel("rx", channel)
        limit = self._rx_offset_limit()
        return None if limit is None else (-limit, limit)

    def _rx_shift(self):
        """The shift the DDC makes at the radio for the offset: the other way where a converter mirrors the spectrum"""
        return -self._rx_offset if self.get_rx_inverted(0) else self._rx_offset

    def _apply_rx_offset(self, hz, flush=False):
        """Make `hz` the offset: the DDC's shift, and the frequency each channel reports (moving by what the offset did)"""
        at = self._rx_mark()
        before, self._rx_offset = self._rx_offset, hz
        self._set_rx_shift(self._rx_shift())
        # Every channel's frequency is read before any is set: one never tuned reads as channel 0's, and channels sharing
        # an oscillator are all set by the first
        alone = self.caps.shared.get("freq", "channel") == "channel"
        freqs = [self._tuning.get(("freq", self._direction("rx", ch), ch), self._now_freq)
                 for ch in range(self.caps.channels.get("rx") or 1)]
        for ch, freq in enumerate(freqs if alone else freqs[:1]):
            self._tuned("freq", freq + (hz - before), ("rx",), ch, flush, at)
    def _rx_offset_limit(self):
        """The most the offset may be [Hz], or None: no DDC to offset with"""
        return None
    def _set_rx_shift(self, hz):
        """The DDC's shift [Hz]: what it moves to 0 Hz"""

    def get_tx_freq(self, channel=0):
        """Transmit center frequency [Hz] last set for this channel (None: never set)"""
        return self._tuning.get(("freq", self._direction("tx", channel), channel))

    # --- what a driver reads and records of its tuning (`pysdrlib.contributing`) --- #
    @property
    def _rx_rate(self):
        """The receive sample rate [Hz] now; in a rate hook, the one being set (as the hardware is asked for it)"""
        return self._now_rate
    @property
    def _rx_freq(self):
        """The receive frequency [Hz] of channel 0 now (in a frequency hook: still the one before)"""
        return self._now_freq

    def _assume(self, freq=None, rate=None):
        """What the device is at before anything is set, where it is given rather than set (a recording, a stream
        someone publishes, a server's device). None: leave it"""
        if freq is not None:
            self._now_freq = freq
        if rate is not None:
            self._now_rate = rate

    def _tuned_value(self, kind, direction, channel=0):
        """The "freq" or "rate" last set (nominal), None if never"""
        return self._tuning.get((kind, direction, channel))

    def _record_tuning(self, kind, direction, value):
        """Record a "freq" or "rate" the device changed by itself (not the value a hook was asked for: a hook returns
        that), for every channel of `direction`. The receive stream is not marked"""
        for ch in range(self.caps.channels.get(direction, 1) or 1):
            self._tuning[(kind, direction, ch)] = value
        if direction == "rx" and kind == "rate":
            self._now_rate = self._rate_moved = value
        elif direction == "rx":
            self._now_freq = value

    def _record_gain_mode(self, direction, mode, channel=0):
        """The gain mode the radio went to by itself (setting a gain turned its automatic gain off)"""
        self._gain_mode[(direction, channel)] = mode

    def _stream_starts_at(self, channel, freq=None, rate=None):
        """What a source that knows better than the settings says its stream starts at (call from `_start_rx`)"""
        for kind, value in (("freq", freq), ("rate", rate)):
            if value is not None:
                self._rxstate.starts_at(kind, channel, value)

    def _record_change(self, index, kind, value, channel=0):
        """A receive setting changed at stream index `index`, by the source's doing: report it in `RxMeta.events`"""
        self._rxstate.record(index, kind, value, channel)

    def _reset_channels(self):
        """Back to channel 0 alone each way (the device's channels changed)"""
        self._rx_channels = self._tx_channels = (0,)

    def _forget_caps(self):
        """`caps` changed: work them out again when next asked"""
        self._caps = None

    # --- what a server relaying the stream takes from a device --- #
    def stream_start(self):
        """How the receive stream starts, for who passes it on (`pysdrlib.remote`): {"channels": [...], "freq":
        [[channel, Hz]], "rate": [[channel, S/s]]}"""
        channels = list(self.rx_channels)
        start = {"channels": channels}
        for kind, otherwise in (("freq", self._now_freq), ("rate", self._now_rate)):
            start[kind] = [[ch, self._rxstate.value(kind, ch, otherwise)] for ch in channels]
        return start

    def take_stream_changes(self) -> StreamChanges:
        """The receive stream's changes and timestamps not yet taken (and forget them), and the index before which it
        is to be skipped. For who passes the stream on with `read_available`, which reports none of them
        (`pysdrlib.remote`); `read` is the way to receive"""
        events, stamps = self._rxstate.take_changes()
        return StreamChanges(events, stamps, self._rxstate.discard)

    @property
    def stream_number(self) -> int:
        """Counts the streams this device has seen start by themselves (a server's stream, restarted by another); a
        local device's start only with `start_rx`: 0"""
        return 0

    def _tune_rate(self, rate, direction, channel, flush, refuse=False):
        """The work of `set_*_sample_rate`; `direction` None: both (what a correction re-applies). refuse: a rate out of
        range raises (one the caller named for the transmitter), else it is held to the range"""
        self.log.trace("set_sample_rate(%s, %s)", rate, direction)
        self._ensure_open(f"set_{direction or 'rx'}_sample_rate")
        self._need_tx(direction)
        dirs = self._tuned_directions(direction, channel, "rate")
        if rate is None:
            rate, refuse = self.caps.default_rate, False
        else:
            self._finite(rate, "Sample rate")
            if rate <= 0:   # (not a rate to hold to the range: a mistake)
                raise err.InvalidValue(f"Sample rate must be above 0, not {rate:,}")
        receive = "rx" in dirs and direction != "tx"
        rate = self._within(rate, (self.caps.rx_rates or self.caps.rates) if receive else self.caps.rates, "Sample rate",
                            refuse)
        # A rate the receiver can't make: the hardware's rate from which a DDC makes it (NativeDevice), else None
        source = self._rx_ddc_for(rate) if receive else None
        nominal = source or rate
        scale = self._ppm_scale()
        hw = nominal / scale if self._ppm else nominal
        if hw != nominal and not _caps.contains(self.caps.rates, hw):
            hw, scale = nominal, 1.0    # discrete rates: the hardware can't be asked for a corrected one
        ddc_before = self._rx_ddc_wanted(rate / scale if source else None, hw) if "rx" in dirs else None
        rx_before = self._now_rate
        at = self._rx_mark()
        self._now_rate = hw     # (`_rx_rate` in a hook: the rate being set)
        self._rate_moved = None
        done, rx_set = [], False
        try:
            for d in self._hooked(direction, dirs, "rate"):
                setter = self._set_rx_sample_rate if d == "rx" else self._set_tx_sample_rate
                done.append(setter(hw, channel=channel))
                rx_set = rx_set or d == "rx"
        except BaseException:
            if not rx_set:   # refused: the receiver is at the rate it was
                self._now_rate = rx_before
                if ddc_before is not None:
                    self._rx_ddc_wanted(*ddc_before)
            raise
        actual = next((a for a in done if a is not None), hw)   # (nothing said: as asked)
        hardware = nominal if actual == hw else actual * scale
        rate = hardware if not source else self._rx_ddc_made() * scale   # (what the DDC makes of what the hardware chose)
        if "rx" in dirs:
            self._now_rate = rate
        else:   # the receiver's is as it was, unless the transmit hook moved it with it (and said so)
            self._now_rate = rx_before if self._rate_moved is None else self._rate_moved
        self._tuned("rate", rate, dirs, channel, flush, at)
        if source and "tx" in dirs:   # a transmitter on the same clock runs at the hardware's rate: it has no DDC
            for ch in range(self.caps.channels.get("tx", 1) or 1):
                self._tuning[("rate", "tx", ch)] = hardware
        self._usb_check(hardware, len(self._rx_channels) if "rx" in dirs else 1)
        return rate
    def _tune_freq(self, freq, direction, channel, flush, refuse=False):
        """The work of `set_*_freq`; `direction` None: both (what a correction re-applies). refuse: a frequency the radio
        can't tune raises (one the caller named), else it is held to the range"""
        self.log.trace("set_freq(%s, %s)", freq, direction)
        self._ensure_open(f"set_{direction or 'rx'}_freq")
        self._need_tx(direction)
        dirs = self._tuned_directions(direction, channel, "freq")
        ports = {d: self._antenna.get((d, channel)) for d in dirs}
        were = {}   # where none was selected: the port the radio was on before one was picked
        if freq is None:
            refuse = False
        else:
            for d in dirs:
                self._auto_port(d, channel, freq, were)
        chain = self._chain(direction or "rx", channel)    # hardware between the radio and the air (None: none)
        if freq is None:
            freq = self.caps.default_freq if chain is None else chain.to_rf(self.caps.default_freq)
        radio = freq if chain is None else chain.to_if(freq)    # what the radio itself tunes
        reach = self.caps.freq
        if (direction or "rx") == "rx" and self._rx_offset:   # (the radio is tuned that far from the stream's centre)
            shift = self._rx_shift()
            reach = [_caps.Range(r.lo + shift, r.hi + shift, r.step) for r in reach]
        try:
            held = self._within(radio, reach, "Frequency", refuse)
        except err.InvalidValue as exc:
            self._restore_ports(ports, were, channel)
            if chain is None or not math.isfinite(radio):
                raise
            lo, hi = chain.span_to_rf(min(r.lo for r in reach), max(r.hi for r in reach))
            raise err.InvalidValue(f"{freq:,.0f} Hz is not between {lo:,.0f} and {hi:,.0f}, what the radio reaches "
                                   f"through {chain.name or 'its converter'}") from exc
        if held != radio:
            radio, freq = held, held if chain is None else chain.to_rf(held)
        at = self._rx_mark()
        for d in self._hooked(direction, dirs, "freq"):
            link = chain if d == (direction or "rx") else self._chain(d, channel)
            hw = radio if link is chain else (freq if link is None else link.to_if(freq))
            if d == "rx" and self._rx_offset:   # (the DDC moves it the rest of the way)
                hw -= self._rx_shift()
            hw = hw / self._ppm_scale() if self._ppm else hw
            (self._set_rx_freq if d == "rx" else self._set_tx_freq)(hw, channel=channel)
        self._tuned("freq", freq, dirs, channel, flush, at)
        if "rx" in dirs and self._notches:   # (they stay where they are over the air)
            self._refresh_notches()
        return freq

    def _chain(self, direction, channel=0):
        """The chain (`caps.chains`) the signal of this direction goes through: the one of the antenna port selected, else the
        one for any port, else the first. None: nothing between the radio and the air"""
        return self._chain_for_port(direction, self._antenna.get((direction, channel)), channel)

    def _chain_for_port(self, direction, port, channel=0):
        """The chain behind `port` on `channel`: of those on this channel (or any), the one of the port, else the one for any
        port; one on the channel itself before one on any. A port with neither has nothing between it and the air (None).
        With no port selected (the radio's default, not known), the one for any port, else the first"""
        chains = [c for c in self.caps.chains if c.direction == direction and c.channel in (None, channel)]
        if not chains:
            return None
        def rank(c):
            return (0 if port is not None and c.port == port else 1 if c.port is None else 2, c.channel is None)
        best = min(chains, key=rank)
        if port is not None and best.port not in (None, port):
            return None   # another port's chain: not this one's
        return best

    def _ports_to_pick(self, d, channel):
        """The antenna ports tuning picks from (`_auto_port`): none where the program chose, there is one, or no chain
        names a port"""
        ports = list(self.caps.antennas.get(d) or ())
        if (d, channel) in self._antenna_chosen or len(ports) < 2 or not any(
                c.direction == d and c.port is not None and c.channel in (None, channel) for c in self.caps.chains):
            return []
        return ports

    def _freq_range(self, d, channel):
        self._need_tx(d)
        lo, hi = min(r.lo for r in self.caps.freq), max(r.hi for r in self.caps.freq)   # (as `_within` holds it)
        if d == "rx" and self._rx_offset:
            shift = self._rx_shift()
            lo, hi = lo + shift, hi + shift
        chains = [self._chain_for_port(d, p, channel) for p in self._ports_to_pick(d, channel)] or [self._chain(d, channel)]
        spans = [_caps.Range(*((lo, hi) if c is None else c.span_to_rf(lo, hi))) for c in chains]
        return [_caps.Range(a, b) for a, b in _caps.merged(spans)]

    def get_rx_freq_range(self, channel=0) -> list:
        """The frequencies over the air that `set_rx_freq` accepts on this channel as things are, as [`Range`]
        (`any(f in r for r in ranges)`): what the radio tunes, through the converter between it and the air (each antenna
        port's, where tuning picks the port), moved by `set_rx_offset`. An antenna's usable band is not counted
        (`caps.chains` has it)"""
        return self._freq_range("rx", channel)

    def get_tx_freq_range(self, channel=0) -> list:
        """`get_rx_freq_range`, for `set_tx_freq`"""
        return self._freq_range("tx", channel)

    def _auto_port(self, d, channel, freq, were=None):
        """Select the antenna port of `d` on `channel` best at `freq` Hz over the air (and the band the rate spans around
        it), by the chains that say what is on each port (`caps.chains`: an antenna's `optimal`/`usable` ranges, a
        converter's reach). Not where the program chose the port itself, the radio has one port, or no chain names a port
        (nothing to tell them apart). Ties keep the port selected, else the first listed. were: where none was selected
        and one is now, {d: the port the radio was on} is put in it"""
        ports = self._ports_to_pick(d, channel)
        if not ports:
            return
        rate = self._tuning.get(("rate", d, channel), self._now_rate)
        current = self._antenna.get((d, channel))
        def score(item):
            i, port = item
            return (*_caps.chain_fit(self.caps, self._chain_for_port(d, port, channel), freq, rate), port != current, i)
        best = min(enumerate(ports), key=score)[1]
        if best == current:
            return
        if current is None and were is not None:
            were[d] = self._get_antenna(d, channel)
        self._set_antenna(d, best, channel=channel)
        self._antenna[(d, channel)] = best
        self.log.debug("%s antenna port %s on channel %s: the best at %.6g Hz", d, best, channel, freq)
        if d == "rx":
            self._note("antenna", best, channel, False)

    def _restore_ports(self, ports, were, channel):
        """Put back the antenna ports that a tuning refused had picked others over. ports: {direction: the one selected
        (None: none was)}; were: {direction: the one the radio was on}"""
        for d, name in ports.items():
            if self._antenna.get((d, channel)) == name:
                continue
            back = were.get(d) if name is None else name
            if back is None:   # (the radio can't say what it was on: what is selected is where it is)
                continue
            self._set_antenna(d, back, channel=channel)
            if name is None:
                del self._antenna[(d, channel)]
            else:
                self._antenna[(d, channel)] = name
            if d == "rx":
                self._note("antenna", back, channel, False)

    def _need_tx(self, direction):
        if direction == "tx" and not self.caps.channels.get("tx"):
            raise err.NotSupported(f"{type(self).NAME} can't transmit")

    def set_freq_correction(self, ppm, channel=0, accuracy=None):
        """Error of the device's frequency reference in parts per million (positive: it runs fast). Tuning and
        sample rate are both corrected, so `set_rx_freq(f)` gives f and `set_rx_sample_rate(r)` gives r (the rate only
        where the device has continuous rates). Re-applies them. accuracy: how well `ppm` is known, a standard error
        [ppm] (a calibration's; None: not known), which `get_rx_context` passes on so a reader can say what a frequency is worth"""
        self._ensure_open("set_freq_correction")
        self._check_channel("rx", channel)
        if accuracy is not None and not accuracy >= 0:
            raise ValueError(f"accuracy is a standard error in ppm (>= 0), not {accuracy!r}")
        self._finite(float(ppm), "Frequency correction")
        self._ppm = float(ppm)
        self._ppm_accuracy = None if accuracy is None else float(accuracy)
        for kind, setter in (("freq", self._tune_freq), ("rate", self._tune_rate)):
            shared = self.caps.shared.get(kind, "channel")
            both = self._tuning.get((kind, "rx", 0)) == self._tuning.get((kind, "tx", 0))
            applied = False
            for (k, d, ch), value in sorted(self._tuning.items(), key=lambda kv: (kv[0][1], kv[0][2])):
                if k != kind or (shared != "channel" and ch) or ((shared == "device" or both) and d != "rx" and not ch):
                    continue   # one call per synthesizer / clock
                setter(value, None if shared == "device" or (both and not ch) else d, ch, False)
                applied = True
            if not applied:
                setter(self._now_freq if kind == "freq" else self._now_rate, None, channel, False)
        return self._ppm
    def get_freq_correction(self, channel=0):
        """Frequency reference error [ppm] last set with `set_freq_correction`"""
        return self._ppm
    def get_freq_correction_accuracy(self, channel=0):
        """How well the reference's error is known [ppm, a standard error], as given to `set_freq_correction` (None: not known)"""
        return self._ppm_accuracy

    # ------------------------------------------------------------------ gain
    # set_rx_gain takes a fraction of the device's range (for code that should run on any radio), decibels (units.dB) or
    # "auto". It takes a `stage` (see `rx_gain_stages()`) to set one stage instead of the total, which the device splits
    # across its stages; set_rx_gain_db sets one stage, in decibels. Receive and transmit are separate calls, as for frequency.
    def set_rx_gain(self, gain=None, stage=None, channel=0, flush=False):
        """The receive gain, of the total or of one `stage`. `gain` is
        - a number: a fraction of the device's range, 0.0 its least, 1.0 its most (linear in dB). The same fraction is the
          same place in the range on every device, so it is what code for more than one kind of radio gives. A number
          outside 0-1 raises `err.InvalidValue` rather than being clamped: it is nearly always meant as decibels
        - `units.dB(30)`: decibels, which mean different things on different radios
        - "auto": the highest gain that doesn't clip what is there now (`find_gain`; not for one stage)
        - "auto-snr": the least gain that gives the best SNR, below that (`find_gain(goal="snr")`)
        - None: the defaults
        flush: while receiving, discard what was received before the change and its settling time (see `set_rx_freq`).
        Returns the gain in effect, as it was asked for: a `units.dB` for a `units.dB`, else the fraction"""
        if isinstance(gain, str) and gain in _capture.AUTO:
            if stage is not None:
                raise err.InvalidValue(f'set_rx_gain: "{gain}" sets the total gain, not one stage\'s')
            return self.find_gain(channel=channel, goal=_capture.AUTO[gain])
        return self._set_gain(gain, "rx", stage, channel, flush)
    def set_tx_gain(self, gain=None, stage=None, channel=0):
        """The transmit gain: a fraction of the device's range, `units.dB(30)` or None (see `set_rx_gain`; there is no
        "auto"). Returns the gain in effect: a `units.dB` for a `units.dB`, else the fraction"""
        return self._set_gain(gain, "tx", stage, channel, False)
    def get_rx_gain(self, stage=None, channel=0):
        """The receive gain last set, as a fraction of the device's range (None before a gain was set); `get_rx_gain_db`
        has decibels"""
        return self._get_gain("rx", stage, channel)
    def get_tx_gain(self, stage=None, channel=0):
        """The transmit gain last set, as a fraction of the device's range (None before a gain was set)"""
        return self._get_gain("tx", stage, channel)

    def set_rx_gain_db(self, gain, stage, channel=0, flush=False):
        """One receive stage's gain in decibels (None: its default). The total is `set_rx_gain(units.dB(...))`.
        Returns the stage's gain in effect"""
        if stage is None:
            raise err.InvalidValue("set_rx_gain_db sets one stage: for the total use set_rx_gain(units.dB(...))")
        return self._set_gain_db("rx", gain, stage, channel, flush)
    def set_tx_gain_db(self, gain, stage, channel=0):
        """One transmit stage's gain in decibels (see `set_rx_gain_db`). Returns the gain in effect"""
        if stage is None:
            raise err.InvalidValue("set_tx_gain_db sets one stage: for the total use set_tx_gain(units.dB(...))")
        return self._set_gain_db("tx", gain, stage, channel, False)
    def get_rx_gain_db(self, stage=None, channel=0):
        """The receive gain last set in decibels: a stage's, or the total of the stages (None before any was set)"""
        return self._get_gain_db("rx", stage, channel)
    def get_tx_gain_db(self, stage=None, channel=0):
        """The transmit gain last set in decibels: a stage's, or the total of the stages (None before any was set)"""
        return self._get_gain_db("tx", stage, channel)
    def get_rx_gains_db(self, channel=0):
        """{stage name: gain [dB]} of what each receive stage was last set to (stages never set are missing)"""
        return self._get_gains_db("rx", channel)
    def get_tx_gains_db(self, channel=0):
        """{stage name: gain [dB]} of what each transmit stage was last set to"""
        return self._get_gains_db("tx", channel)

    def rx_gain_stages(self, channel=0):
        """{stage name: GainStage} of the receiver, as the device names its stages (`stage=` of the gain calls)"""
        return dict(self.caps.gains[self._direction("rx", channel)])
    def tx_gain_stages(self, channel=0):
        """{stage name: GainStage} of the transmitter"""
        return dict(self.caps.gains[self._direction("tx", channel)])

    def _set_gain(self, fraction, d, stage, channel, flush):
        self._ensure_open(f"set_{d}_gain")
        if isinstance(fraction, units.dB):
            self._set_gain_db(d, fraction.value, stage, channel, flush)
            got = self._get_gain_db(d, stage, channel)
            return None if got is None else units.dB(got)   # (None: no stages to say it with)
        gain = None
        if fraction is not None:
            if isinstance(fraction, (str, bool, tuple)):
                raise err.InvalidValue(f"set_{d}_gain takes a fraction (0 to 1) or units.dB(...), not {fraction!r}")
            lo, hi = self._gain_span(stage, self._direction(d, channel))
            if not 0.0 <= fraction <= 1.0:
                raise err.InvalidValue(f"set_{d}_gain takes a fraction of the gain range, 0 to 1, not {fraction}: "
                                       f"for decibels use units.dB({fraction})")
            gain = lo + fraction * (hi - lo)
        # A fraction lands between a stage's steps nearly always: rounding it to one is the call working, not a bad value
        with _gain.quiet_rounding():
            self._set_gain_db(d, gain, stage, channel, flush)
        return self._get_gain(d, stage, channel)

    def _set_gain_db(self, d, gain, stage, channel, flush):
        self.log.trace("set_%s_gain_db(%s, stage=%s)", d, gain, stage)
        self._ensure_open(f"set_{d}_gain_db")
        self._direction(d, channel)
        self._need_tx(d)
        at = self._rx_mark() if d == "rx" else None
        busy, self._gain_busy = self._gain_busy, True
        try:
            if stage is None:
                total = "default" if gain is None else self._check_gain(gain, d)
                (self._set_rx_gain if d == "rx" else self._set_tx_gain)(total, channel=channel)
            else:
                name = str(stage).upper()
                setter = getattr(self, f"_set_{d}_{name.lower()}_gain", None)
                if name not in self.caps.gains[d] or setter is None:
                    raise err.NotSupported(f"{type(self).NAME} has no {d.upper()} gain stage {stage!r} (it has {list(self.caps.gains[d])})")
                self._set_gain_stage(d, name, gain, setter, channel)
        finally:
            self._gain_busy = busy
        value = self._get_gain_db(d, stage, channel)
        if d == "rx" and not busy:   # (called by a hook of another gain call: that one marks the stream)
            self._note("gain", value, channel, flush, at=at)
        return value

    def _get_gain_db(self, d, stage, channel):
        values = self._gain_values.get((self._direction(d, channel), channel), {})
        if stage is not None:
            return values.get(str(stage).upper())
        return sum(values.values()) if values else None

    def _get_gains_db(self, d, channel):
        return dict(self._gain_values.get((self._direction(d, channel), channel), {}))

    def _get_gain(self, d, stage, channel):
        gain = self._get_gain_db(d, stage, channel)
        if gain is None:
            return None
        lo, hi = self._gain_span(stage, d)
        return 0.0 if hi == lo else (gain - lo) / (hi - lo)

    def _gain_span(self, stage, d):
        if stage is None:
            r = self.caps.gain_range(d)
            return r.lo, r.hi
        spec = self.caps.gains[d].get(str(stage).upper())
        if spec is None:
            raise err.NotSupported(f"{type(self).NAME} has no {d.upper()} gain stage {stage!r} (it has {list(self.caps.gains[d])})")
        return spec.min, spec.max

    def rx_gain_modes(self, channel=0):
        """["manual"] and, when the receiver can set its own gain, "agc"; and pysdrlib's "track" and "track-snr\""""
        return list(self.caps.gain_modes[self._direction("rx", channel)])
    def tx_gain_modes(self, channel=0):
        """The transmitter's gain modes (["manual"])"""
        return list(self.caps.gain_modes[self._direction("tx", channel)])
    def set_rx_gain_mode(self, mode, channel=0):
        """"agc": the radio sets its own gain as it receives, "manual": the gain last set (`set_rx_gain("auto")` is another
        thing: pysdrlib measures and sets a gain once, on any radio). "track" and "track-snr" (every
        receiver with gain stages): `find_gain` (goal "clip" or "snr") searched again between reads when receiving
        starts, the channel is retuned, a read clips, or the noise floor moves and stays moved (`pysdrlib.base.track`).
        Raises `err.NotSupported` for a mode the device lacks"""
        return self._set_gain_mode_of("rx", mode, channel)
    def set_tx_gain_mode(self, mode, channel=0):
        """The transmitter's gain mode (see `set_rx_gain_mode`)"""
        return self._set_gain_mode_of("tx", mode, channel)
    def get_rx_gain_mode(self, channel=0):
        """Current receive gain mode, "manual" unless `set_rx_gain_mode` changed it"""
        return self._gain_mode.get((self._direction("rx", channel), channel), "manual")
    def get_tx_gain_mode(self, channel=0):
        """Current transmit gain mode"""
        return self._gain_mode.get((self._direction("tx", channel), channel), "manual")

    def _set_gain_mode_of(self, d, mode, channel):
        self._direction(d, channel)
        self._ensure_open(f"set_{d}_gain_mode")
        if mode not in self.caps.gain_modes[d]:
            raise err.NotSupported(f"{type(self).NAME} has no {d.upper()} gain mode {mode!r} (it has {self.caps.gain_modes[d]})")
        now = self._gain_mode.get((d, channel), "manual")
        radio_now = "manual" if now in _track.MODES else now     # (tracking leaves the radio itself in manual)
        radio = "manual" if d == "rx" and mode in _track.MODES else mode   # (the tracker's gain: the radio's AGC off)
        if radio != radio_now:   # only a change reaches the radio: one with no modes of its own is always in manual
            self._set_gain_mode(d, radio, channel=channel)
        if d == "rx" and mode in _track.MODES:
            self._trackers[channel] = _track.Tracker(_track.MODES[mode])
        elif d == "rx":
            self._trackers.pop(channel, None)
        self._gain_mode[(d, channel)] = mode
        return mode

    def _track_read(self, channels, samples, metas):
        """After a read: the tracked channels' gains searched again where it showed a reason to (`base.track`)"""
        if self._tracking:
            return
        now = time.monotonic()
        due = {}
        for i, ch in enumerate(channels):
            tracker = self._trackers.get(ch)
            if tracker is not None:
                retuned = any(e.kind in ("freq", "rate") for e in metas[i].events)
                why = tracker.observe(now, samples[i], retuned)
                if why:
                    due[ch] = why
        if not due:
            return
        self._tracking = True
        try:
            for goal in sorted({self._trackers[ch].goal for ch in due}):
                chs = [ch for ch in due if self._trackers[ch].goal == goal]
                before = {ch: self.get_rx_gain_db(channel=ch) for ch in chs}
                try:
                    self.find_gain(channel=chs if len(chs) > 1 else chs[0], goal=goal, near=before)
                except Exception as exc:   # (a search that failed is tried again after the hold, not every read)
                    self.log.warning("gain tracking: the search on channel %s failed: %s", chs, exc)
                for ch in chs:
                    self.log.info("gain tracking: channel %s %s: %g -> %g dB", ch, due[ch], before[ch],
                                  self.get_rx_gain_db(channel=ch))
                    self._trackers[ch].searched(time.monotonic())
        finally:
            self._tracking = False

    # ------------------------------------------------------------------ filter, antenna, clock
    def set_rx_bandwidth(self, bandwidth=None, channel=0):
        """Receive analog filter bandwidth [Hz]: the narrowest the device has that is at least `bandwidth` (None: the
        sample rate). Returns the bandwidth set"""
        return self._set_bandwidth_of("rx", bandwidth, channel)
    def set_tx_bandwidth(self, bandwidth=None, channel=0):
        """Transmit analog filter bandwidth [Hz] (see `set_rx_bandwidth`). Returns the bandwidth set"""
        return self._set_bandwidth_of("tx", bandwidth, channel)
    def get_rx_bandwidth(self, channel=0):
        """Receive analog filter bandwidth [Hz]: the one last set, else the radio's own choice where it can say (None:
        it can't, or it has no filter)"""
        return self._bandwidth_now("rx", channel)
    def get_tx_bandwidth(self, channel=0):
        """Transmit analog filter bandwidth [Hz] (see `get_rx_bandwidth`)"""
        return self._bandwidth_now("tx", channel)

    def _bandwidth_now(self, d, channel):
        self._direction(d, channel)
        found = self._bandwidth.get((d, channel))
        return self._get_bandwidth(d, channel) if found is None and self._state["open"] else found

    def _set_bandwidth_of(self, d, bandwidth, channel):
        self._direction(d, channel)
        self._ensure_open(f"set_{d}_bandwidth")
        ranges = self.caps.bandwidths[d]
        if not ranges:
            raise err.NotSupported(f"{type(self).NAME} has no adjustable {d.upper()} filter")
        want = self._now_rate if bandwidth is None else bandwidth
        self._finite(want, "Bandwidth")
        fits = [r for r in ranges if r.hi >= want]
        if fits:
            bw = min(max(want, r.lo) for r in fits)
        else:
            bw = max(r.hi for r in ranges)
            self._invalid(f"Bandwidth {want:,.0f} is wider than {type(self).NAME} allows, using {bw:,.0f}")
        at = self._rx_mark() if d == "rx" else None
        bw = self._set_bandwidth(d, bw, channel=channel) or bw
        self._bandwidth[(d, channel)] = bw
        if d == "rx":
            self._note("bandwidth", bw, channel, False, at=at)
        return bw

    def rx_antennas(self, channel=0):
        """The receiver's selectable antenna ports ([]: just the one)"""
        return list(self.caps.antennas[self._direction("rx", channel)])
    def tx_antennas(self, channel=0):
        """The transmitter's selectable antenna ports ([]: just the one)"""
        return list(self.caps.antennas[self._direction("tx", channel)])
    def rx_antenna_info(self, channel=0):
        """Each receive antenna port and what is on it, as `rx_antennas` lists them (one entry, port None, when there is
        just the one): [{"port", "chain", "antenna", "inverted", "selected"}]. chain: the name of the `caps.Chain` the
        port goes through (None: none declared); antenna: `Chain.describe()` of the antenna fitted (None: not known;
        `pysdrlib.base.antennas.format_antenna` makes text of it); inverted: whether the spectrum comes mirrored there
        (see `get_rx_inverted`); selected: whether it is the port in use (None for each of several when none was ever
        selected: the radio's default)"""
        return self._antenna_info("rx", channel)
    def tx_antenna_info(self, channel=0):
        """Each transmit antenna port and what is on it: as `rx_antenna_info`"""
        return self._antenna_info("tx", channel)

    def _antenna_info(self, d, channel):
        self._direction(d, channel)
        ports = list(self.caps.antennas[d]) or [None]
        chosen = self._antenna.get((d, channel))
        out = []
        for port in ports:
            chain = self._chain_for_port(d, port, channel)
            out.append({"port": port, "chain": (chain.name or None) if chain else None,
                        "antenna": chain.describe() if chain else None, "inverted": bool(chain and chain.invert),
                        "selected": True if len(ports) == 1 else (None if chosen is None else port == chosen)})
        return out

    def set_rx_antenna(self, name, channel=0):
        """Select a receive antenna port by name (see `rx_antennas`), and keep it whatever the frequency. "auto" (or None):
        let the frequency pick again, as it does until a port is chosen: each `set_rx_freq` selects the port whose
        antenna (`caps.chains`) is best there, reported as an "antenna" `Event` while receiving. Raises
        `err.NotSupported` for a name the device lacks"""
        return self._set_antenna_of("rx", name, channel)
    def set_tx_antenna(self, name, channel=0):
        """Select a transmit antenna port by name (see `tx_antennas`); "auto" (or None): picked by frequency, as
        `set_rx_antenna` says"""
        return self._set_antenna_of("tx", name, channel)
    def get_rx_antenna(self, channel=0):
        """The receive antenna port: the one last selected, else the one the radio is on (None: it has no ports to
        name, or can't say)"""
        return self._antenna_now("rx", channel)
    def get_tx_antenna(self, channel=0):
        """The transmit antenna port (see `get_rx_antenna`)"""
        return self._antenna_now("tx", channel)

    def _antenna_now(self, d, channel):
        self._direction(d, channel)
        found = self._antenna.get((d, channel))
        if found is not None or not self._state["open"]:
            return found
        if (d, channel) not in self._port_found:   # (asked once: until a port is selected the radio stays on it)
            self._port_found[(d, channel)] = self._get_antenna(d, channel)
        return self._port_found[(d, channel)]

    def _set_antenna_of(self, d, name, channel):
        self._direction(d, channel)
        self._ensure_open(f"set_{d}_antenna")
        if name is None or name == "auto":
            self._antenna_chosen.discard((d, channel))
            tuned = self._tuning.get(("freq", d, channel))
            if tuned is not None:
                before = self._chain(d, channel)
                self._auto_port(d, channel, tuned)
                if self._chain(d, channel) is not before:
                    self._tune_freq(tuned, d, channel, False)
            return self._antenna.get((d, channel))
        if name not in self.caps.antennas[d]:
            raise err.NotSupported(f"{type(self).NAME} has no {d.upper()} antenna {name!r} (it has {self.caps.antennas[d]})")
        before = self._chain(d, channel)
        self._set_antenna(d, name, channel=channel)
        self._antenna[(d, channel)] = name
        self._antenna_chosen.add((d, channel))
        after = self._chain(d, channel)
        tuned = self._tuning.get(("freq", d, channel))
        if after is not before and tuned is not None:    # another chain moves frequencies differently: tune the same one over the air through it
            self._tune_freq(tuned, d, channel, False)
        return name

    def clock_sources(self):
        """Reference clock sources ([]: not selectable)"""
        return list(self.caps.clock_sources)
    def set_clock_source(self, name):
        """Select the reference clock by name (see `clock_sources`). Raises `err.NotSupported` for a name the device lacks"""
        self._ensure_open("set_clock_source")
        if name not in self.caps.clock_sources:
            raise err.NotSupported(f"{type(self).NAME} has no clock source {name!r} (it has {self.caps.clock_sources})")
        self._set_clock_source(name)
        self._clock_source = name
        return name
    def get_clock_source(self):
        """The reference clock last selected (None: never set)"""
        return self._clock_source

    def set_bias_t(self, bias):
        """Set bias-t"""
        self.log.trace("set_bias_t(%s)", bias)
        self._ensure_open("set_bias_t")
        self._set_bias_t(bias)
        self._settings[("bias_t", 0)] = bool(bias)

    # ------------------------------------------------------------------ sensors and the device's clock
    def sensors(self, channel=0):
        """{name: value} of what the radio measures of itself and a channel ({}: nothing). Names are the radio's own,
        after "mboard.", "rx." or "tx.": mboard.ref_locked, rx.lo_locked, rx.rssi"""
        self._ensure_open("sensors")
        self._check_channel("rx", channel)
        return self._sensors(channel)
    def get_time(self):
        """The device's time [s]. Raises `err.NotSupported` for a radio without a clock (`caps.hardware_time`)"""
        self._need_clock("get_time")
        return self._get_time()
    def set_time(self, seconds=0.0, at_pps=False):
        """Set the device's time; at_pps: on the next PPS edge (to align several radios: see the clock and time sources).
        Raises `err.NotSupported` for a radio without a clock"""
        self._need_clock("set_time")
        self._finite(float(seconds), "Time")
        self._set_time(float(seconds), bool(at_pps))
    def _need_clock(self, what):
        self._ensure_open(what)
        if not self.caps.hardware_time:
            raise err.NotSupported(f"{type(self).NAME} has no clock of its own")

    # ------------------------------------------------------------------ device-specific settings
    def settings(self):
        """{name: caps.Setting}: everything else this device can be told (dither, AGC, test modes...)"""
        return dict(self.caps.settings)
    def set_setting(self, name, value, channel=0):
        """Apply one of `settings()` (to `channel`, where the setting is per channel). Returns the value set"""
        self._ensure_open("set_setting")
        self._check_channel("rx", channel)
        spec = self.caps.settings.get(name)
        if spec is None:
            raise err.NotSupported(f"{type(self).NAME} has no setting {name!r} (it has {list(self.caps.settings)})")
        try:
            value = spec.coerce(value)
        except ValueError as e:
            raise err.InvalidValue(f"{name}: {e}") from None
        if spec.choices is not None and value not in spec.choices:
            raise err.InvalidValue(f"{name} must be one of {spec.choices}, not {value!r}")
        method = getattr(self, spec.method)
        method(value, channel=channel) if spec.per_channel else method(value)
        self._settings[(name, channel)] = value
        return value
    def get_setting(self, name, channel=0):
        """Value of a device specific setting listed in `caps.settings`. Raises `err.NotSupported` for an unknown name"""
        spec = self.caps.settings.get(name)
        if spec is None:
            raise err.NotSupported(f"{type(self).NAME} has no setting {name!r}")
        if spec.getter:
            getter = getattr(self, spec.getter)
            return getter(channel=channel) if spec.per_channel else getter()
        return self._settings.get((name, channel), spec.default)

    # ------------------------------------------------------------------ capabilities
    @property
    def caps(self) -> "_caps.Capabilities":
        """What this device can do (see pysdrlib.base.caps). Refined by the driver once open"""
        is_open = self._state["open"]
        if self._caps is None or self._caps_open != is_open:
            c = _caps.for_class(type(self))
            c.settings.update(type(self).SETTINGS)
            if isinstance(getattr(type(self), "ddc", None), property) and type(self).DDC and "ddc" not in c.settings:
                c.settings["ddc"] = _caps.Setting(bool, "Software DDC for receive rates the hardware can't make", "_set_ddc",
                                                  getter="_get_ddc", default=True)
                c.settings["ddc_bandwidth"] = _caps.Setting(float, "Share of the DDC's rate out that is passband (0.5 to 0.92)",
                                                            "_set_ddc_bandwidth", getter="_get_ddc_bandwidth",
                                                            default=settings.native.DDC_BANDWIDTH)
                c.settings["ddc_rejection"] = _caps.Setting(float, "How far down the DDC's stopband is [dB] (40 to 140)",
                                                            "_set_ddc_rejection", getter="_get_ddc_rejection",
                                                            default=settings.native.DDC_REJECTION)
            if type(self)._set_bias_t is not Device._set_bias_t and "bias_t" not in c.settings:
                c.settings["bias_t"] = _caps.Setting(bool, "Power on the antenna port (bias tee)", "set_bias_t", default=False)
            if is_open:
                c = self._capabilities(c) or c
                self._usb_info(c)
            c.rx_rates = self._rx_ddc_rates(c) or c.rx_rates
            if self._chains is not None:
                c.chains = list(self._chains)
            if self._ports is not None:
                c.ports = dict(self._ports)
            if self._description is not None:
                c.description = self._description
            if self._info:
                c.station = dict(self._info)
            _track.add_modes(c)
            if self._tx_disabled:
                c = _caps.without_tx(c)
            self._caps, self._caps_open = c, is_open
        return self._caps
    # --- the USB link (`base.usb`) --- #
    def _usb_most(self, speed, channels):
        """The highest rate (S/s) a USB link of `speed` (Mbit/s) carries with `channels` channels streaming (None: not
        known, nothing is checked; 0: none). From the bytes a sample takes on the wire (`USB_BYTES`, or SAMPLE_FORMAT's
        I and Q); a driver whose wire differs from what it delivers overrides it (the RX-888 carries its ADC's samples,
        whatever the rate)"""
        size = type(self).USB_BYTES
        fmt = type(self).SAMPLE_FORMAT
        if size is None and fmt is not None:
            size = 2 * fmt.storage / 8
        return None if not size else _usb.carries(speed) / (size * channels)

    def _usb_info(self, c):
        """A USB radio's link in `caps.info`: "usb_speed" ("high": 480 Mbit/s, as bladeRF's library names them) and
        "usb_max_rate", the most it carries of one channel (S/s; `base.usb`)"""
        ids = _usb.ids_of(type(self))
        self._usb_speed = _usb.link_speed(ids, c.info.get("serial")) if ids else None
        if self._usb_speed is None:
            return
        c.info.setdefault("usb_speed", _usb.name(self._usb_speed))
        most = self._usb_most(self._usb_speed, 1)
        if most is not None:
            c.info["usb_max_rate"] = f"{most:.4g}"

    def _usb_check(self, rate, channels):
        """Warn (once for each rate and number of channels) where the USB link can't carry `rate`"""
        self.caps   # (the link is looked at with the caps)
        speed = self._usb_speed
        most = self._usb_most(speed, channels) if speed else None
        if most is None or rate <= most or (rate, channels) in self._usb_warned:
            return
        self._usb_warned.add((rate, channels))
        each = f" with {channels} channels" if channels > 1 else ""
        carries = f"carries about {most / 1e6:.3g} MS/s{each}" if most else f"can't carry its stream{each} at any rate"
        warn.SlowLink(f"{type(self).NAME} is on a USB {_usb.name(speed)} link ({speed:g} Mbit/s), which {carries}, and "
                      f"{rate / 1e6:.4g} MS/s is set: expect dropped samples. A faster port, not shared through a hub, "
                      f"carries more (caps.info['usb_max_rate'])")

    def set_description(self, text):
        """What this unit is to its owner ("BlackSDR B210"), as `caps.description` then says; None or "": nothing. For a
        radio on this machine (a server's is in its frontends file, `pysdrlib.remote.frontends`)"""
        if text is not None and not isinstance(text, str):
            raise TypeError(f"a description is text, not {type(text).__name__}")
        self._description = text or None
        self._caps = None
    def set_station(self, **info):
        """Notes on this unit for people, as `caps.station` then shows them: calibrated (when and how), notes, location,
        max_input_dbm (the strongest signal its input should be given). Nothing acts on them. With no arguments:
        forget them. For a radio on this machine (a server's are in its frontends file)"""
        unknown = set(info) - set(_station.INFO_KEYS)
        if unknown:
            raise TypeError(f"set_station takes {', '.join(_station.INFO_KEYS)}, not {', '.join(sorted(unknown))}")
        self._info = {k: v for k, v in info.items() if v is not None}
        self._caps = None
    def disable_tx(self, disabled=True):
        """Have this unit not transmit: `caps.channels["tx"]` is 0 and `start_tx` raises `err.NotSupported`, as on a radio
        that can't. Stops a transmission under way. It holds for calls through this `Device`, not another program. For a
        radio on this machine (a server's are in its frontends file)"""
        if disabled and self._state["tx"]:
            self.stop_tx()
        self._tx_disabled = bool(disabled)
        self._caps = None

    def set_level_table(self, points):
        """Level calibrations measured beforehand: dicts of freq, span, gain_db (total, or {stage: dB}), offset_db and
        optionally accuracy, channel and port (`station.LevelPoint`). `get_level_calibration` gives the one that fits the
        tuning and gains in use, unless `set_level_calibration`'s holds. [] or None: none"""
        self._level_table = [_station.LevelPoint.make(p) for p in points or []]

    def set_chains(self, chains):
        """The hardware between this radio and the air (`caps.Chain`: an LNB, a converter, and the antenna on it), for a
        radio on this machine (a server's are in its frontends file, `pysdrlib.remote.frontends`). Frequencies are over
        the air from then on: the radio tunes the chain's IF. [] or None: back to the driver's own.
        The radio stays where it is tuned: `get_rx_freq` (and a stream's metadata) then says what that is over the air"""
        for c in chains or []:
            if not isinstance(c, _caps.Chain):
                raise TypeError(f"set_chains takes caps.Chain, not {type(c).__name__}")
        tuned = [(key, self._chain(key[1], key[2])) for key in self._tuning if key[0] == "freq"]
        cf_chain = self._chain("rx", 0)
        self._chains = list(chains) if chains else None
        self._caps = None

        def moved(freq, direction, channel, before):   # the same radio frequency, through the new chain
            radio = freq if before is None else before.to_if(freq)
            after = self._chain(direction, channel)
            return radio if after is None else after.to_rf(radio)
        self._now_freq = moved(self._now_freq, "rx", 0, cf_chain)
        at = self._rx_mark()
        for key, before in tuned:
            self._tuning[key] = value = moved(self._tuning[key], key[1], key[2], before)
            if key[1] == "rx":
                self._note("freq", value, key[2], False, at=at)
    def set_rx_chain(self, channel=0, **fields):
        """Set fields of the chain a receive channel goes through, keeping the rest: `set_rx_chain(1, polarization="H")`,
        `set_rx_chain(0, lo=9.75e9)` (any of `caps.Chain`'s but `direction` and `channel`; a channel without a chain gets
        one). A chain that was for every channel stays so for the others. Like `set_chains`, for a radio on this machine.
        Returns the chain"""
        return self._set_chain_of("rx", channel, fields)
    def set_tx_chain(self, channel=0, **fields):
        """Set fields of a transmit channel's chain (see `set_rx_chain`)"""
        return self._set_chain_of("tx", channel, fields)
    def _set_chain_of(self, d, channel, fields):
        self._ensure_open(f"set_{d}_chain")
        self._need_tx(d)
        self._direction(d, channel)   # (a channel it has)
        if {"direction", "channel"} & set(fields):
            raise TypeError(f"set_{d}_chain: direction and channel are which chain, not fields to set")
        chains = list(self.caps.chains)
        chain = self._chain(d, channel)
        if chain is None:
            chain = new = _caps.Chain(direction=d, channel=channel, **fields)
            chains.append(new)
        else:
            if "antenna" in fields:
                fields = {"info": {}, **fields}   # (the description was the old antenna's)
            new = dataclasses.replace(chain, **{**fields, "channel": channel if (self.caps.channels.get(d) or 1) > 1 else chain.channel})
            if new.channel == chain.channel:
                chains[chains.index(chain)] = new
            else:   # it was for every channel: this one gets its own
                chains.append(new)
        self.set_chains(chains)
        return new
    def get_chains(self):
        """The chains in use (`caps.chains`)"""
        return list(self.caps.chains)
    def set_ports(self, ports):
        """Name the radio's connectors, {name: `caps.Port`}, for `start_rx(ports=...)`, `read(port=...)` and their
        transmit counterparts, for a radio on this machine (a server's are in its frontends file). The device has to be
        open: raises `err.InvalidValue` for a channel or antenna it lacks, and for True where it has a choice of antennas.
        {} or None: no names"""
        self._ensure_open("set_ports")
        for name, port in (ports or {}).items():
            if not isinstance(port, _caps.Port):
                raise TypeError(f"set_ports takes caps.Port, not {type(port).__name__}")
            for d in _caps.DIRECTIONS:
                value = getattr(port, d)
                if value is None:
                    continue
                if port.channel >= (self.caps.channels.get(d) or 0):
                    raise err.InvalidValue(f"port {name!r}: {type(self).NAME} has no {d} channel {port.channel}")
                antennas = self.caps.antennas[d]
                if value is True and len(antennas) > 1:
                    raise err.InvalidValue(f"port {name!r}: say which {d} antenna it is, one of {antennas}")
                if value is not True and value not in antennas:
                    raise err.InvalidValue(f"port {name!r}: {type(self).NAME} has no {d} antenna {value!r} (it has {antennas})")
        self._ports = dict(ports) if ports else None
        self._caps = None
    def get_ports(self):
        """The named connectors (`caps.ports`)"""
        return dict(self.caps.ports)
    def set_rx_order(self, order):
        """Correct a radio whose streams of several channels come back in the wrong order. order[c] is the channel the
        hardware has to be asked for to get channel c's samples ([1, 0]: its two are swapped); None or [0, 1, ...]: no
        correction. Only streams of two or more channels are affected, and only which the driver is asked for: labels,
        metadata, gains and antennas stay with their channel. To find out whether a radio needs it, receive two channels,
        lower one's gain and see which row drops. The device has to be open and not receiving"""
        self._ensure_open("set_rx_order")
        if self._state["rx"]:
            raise err.InvalidValue("stop_rx() before changing the receive order")
        if order is not None:
            count = self.caps.channels.get("rx") or 1
            try:
                order = tuple(order)
                if any(isinstance(c, bool) or int(c) != c for c in order) or sorted(order) != list(range(count)):
                    raise ValueError
            except (TypeError, ValueError):
                raise err.InvalidValue(f"a receive order has each of the {count} receive channels once, not {order!r}") from None
            order = None if order == tuple(range(count)) else tuple(int(c) for c in order)
        if order is not None and not type(self).RX_ORDERABLE:
            raise err.NotSupported(f"{type(self).NAME} streams its channels in one order only: it can't be given another")
        self._rx_order = order
        if len(self._rx_channels) > 1:   # chosen already: the next start_rx() keeps them
            self._set_rx_channels(self._hardware_rx_channels(self._rx_channels))
    def get_rx_order(self):
        """The correction `set_rx_order` made (None: none)"""
        return self._rx_order
    def _hardware_rx_channels(self, channels):
        """What `_set_rx_channels` is given for a stream of `channels`"""
        if self._rx_order is None or len(channels) < 2:
            return channels
        return tuple(self._rx_order[c] for c in channels)
    def get_rx_ports(self) -> tuple:
        """The name of the port each receive channel streaming is on, in stream order (`rx_ports`): that of the antenna
        selected on it (None: no port is named for that, or none was selected where there is a choice)"""
        return self._streaming_ports("rx")
    def get_tx_ports(self) -> tuple:
        """The port of each transmit channel streaming: as `get_rx_ports`"""
        return self._streaming_ports("tx")
    @property
    def rx_ports(self):
        """The named ports the receive stream carries (`get_rx_ports`)"""
        return tuple(self.get_rx_ports())   # (a list, from a server)
    @property
    def tx_ports(self):
        """The named ports the transmit stream carries (`get_tx_ports`)"""
        return tuple(self.get_tx_ports())
    def _streaming_ports(self, d):
        ports = self.caps.ports
        out = []
        for ch in (self._rx_channels if d == "rx" else self._tx_channels):
            chosen = self._antenna.get((d, ch))
            out.append(next((name for name, p in ports.items() if p.channel == ch
                             and (getattr(p, d) is True or (chosen is not None and getattr(p, d) == chosen))), None))
        return tuple(out)
    def _resolve_ports(self, d, ports, channels):
        """`ports` (a name, or several) as [(name, caps.Port)] that can stream together; raises err.InvalidValue"""
        if channels is not None:
            raise err.InvalidValue("give channels or ports, not both")
        names = (ports,) if isinstance(ports, str) else tuple(ports)
        known = self.caps.ports
        out = []
        for name in names:
            port = known.get(name)
            if port is None:
                raise err.InvalidValue(f"no port {name!r} (named: {', '.join(known) or 'none'})")
            if getattr(port, d) is None:
                raise err.InvalidValue(f"port {name!r} has no {d}")
            out.append((name, port))
        for _, port in out:
            self._check_channel(d, port.channel)
        if not out or len({p.channel for _, p in out}) != len(out):
            raise err.InvalidValue(f"{d} ports {names}: one or more, each on a channel of its own")
        return out
    def _select_antennas(self, d, found):
        """Select the antennas of the ports `_resolve_ports` found"""
        for _, port in found:
            antenna = getattr(port, d)
            if antenna is not True:
                (self.set_rx_antenna if d == "rx" else self.set_tx_antenna)(antenna, channel=port.channel)
    def _refuse_other_ports(self, d, ports, channels):
        """`start_*(ports=...)` while that stream runs: raise unless they are the ports it is on"""
        if ports is None:
            return
        names = tuple(name for name, _ in self._resolve_ports(d, ports, channels))
        streaming = self.get_rx_ports() if d == "rx" else self.get_tx_ports()
        if names != tuple(streaming):
            raise err.InvalidValue(f"stop_{d}() before changing ports: the stream is on {tuple(streaming)}, not {names}")

    def get_caps(self):
        """`caps` as plain types (what a remote client receives)"""
        return self.caps.json()

    # ------------------------------------------------------------------ reading
    # (the overloads: what `read` returns, by `meta` and whether `channel` names one channel or several)
    @overload
    def read(self, count: int, timeout: float | None = None, meta: Literal[False] = False, channel: int | None = None,
             on_drop: Any = None, latest: bool = False, port: str | None = None) -> NDArray[np.complex64]: ...
    @overload
    def read(self, count: int, timeout: float | None = None, *, meta: Literal[True], channel: int | None = None,
             on_drop: Any = None, latest: bool = False, port: str | None = None) -> tuple[NDArray[np.complex64], RxMeta]: ...
    @overload
    def read(self, count: int, timeout: float | None = None, meta: Literal[False] = False, *, channel: Sequence[int],
             on_drop: Any = None, latest: bool = False, port: Sequence[str] | None = None) -> NDArray[np.complex64]: ...
    @overload
    def read(self, count: int, timeout: float | None = None, *, meta: Literal[True], channel: Sequence[int],
             on_drop: Any = None, latest: bool = False,
             port: Sequence[str] | None = None) -> tuple[NDArray[np.complex64], list[RxMeta]]: ...
    @overload
    def read(self, count: int, timeout: float | None = None, meta: bool = False, channel: Any = None, on_drop: Any = None,
             latest: bool = False, port: Any = None) -> Any: ...
    def read(self, count, timeout=None, meta=False, channel=None, on_drop=None, latest=False, port=None):
        """Exactly `count` samples (complex64), waiting for them. Raises err.Timeout after `timeout` seconds
        (None: wait as long as the device delivers; a stalled device raises err.StreamStalled).
        meta=True returns (samples, RxMeta): the first sample's index, where samples were lost, retunes...
        port: in place of `channel`, a named port of `rx_ports`, or several.
        channel: one of `rx_channels` (default 0), or several (a sequence): then a (channels, count) array whose rows start at
        the same sample index (the same instant), and a list of RxMeta. (Samples one channel alone lost inside the block
        move the rest of its row: see its `gaps`.)
        on_drop="raise": raise err.Dropped if samples were lost inside this block (`RxMeta.gaps`), for a capture that
        must be contiguous; the exception carries the block (`.samples`, `.meta`, `.lost`). None: return it anyway.
        latest=True: the newest `count` samples at the current settings, for a display: what is queued before them
        is skipped, and so is everything from before the last change of a setting (a retune, a new rate or gain...) and
        its settling (`caps.retune_settle`); if not enough has arrived since, wait for it. The skipped samples are
        counted in `RxMeta.discarded`, not as gaps. A remote viewer learns of its controller's changes from the stream,
        so a read made as one is still on its way returns samples from before it, and `RxMeta.freq` says so"""
        check_on_drop(on_drop)
        if port is not None:
            channel = self._port_channels(port, channel)
        elif channel is None:
            channel = 0
        if latest:
            self._skip_to_latest(int(count), (channel,) if np.isscalar(channel) else tuple(channel))
        if not np.isscalar(channel):
            out, metas = self._read_aligned(int(count), timeout, True, tuple(channel))
            gap_check(on_drop, out, metas)
            if self._trackers:
                self._track_read(tuple(channel), out, metas)
            return (out, metas) if meta else out
        out = np.empty(int(count), dtype=np.complex64)
        m = self._read_into(out, timeout, channel)
        gap_check(on_drop, out, m)
        if self._trackers:
            self._track_read((channel,), out[None], [m])
        return (out, m) if meta else out

    def _port_channels(self, port, channel):
        """The channel (or channels) `read(port=...)` reads: each port named must be the one its channel is receiving on"""
        found = self._resolve_ports("rx", port, channel)
        on = self.rx_ports
        for name, p in found:
            if name not in on and not (p.channel in self._rx_channels and self.get_rx_antenna(p.channel) == p.rx):
                raise err.InvalidValue(f"port {name!r} isn't receiving (start_rx(ports=...) selects it; receiving: {on})")
        return found[0][1].channel if isinstance(port, str) else tuple(p.channel for _, p in found)

    def _read_aligned(self, count, timeout, meta, channels, until=None):
        deadline = None if timeout is None else time.monotonic() + timeout

        def left():
            return None if deadline is None else max(0.0, deadline - time.monotonic())

        def read(n, channel, skip_to=0):
            x = np.empty(n, dtype=np.complex64)
            return x, self._read_into(x, left(), channel, skip_to, until)

        # A block of each channel in turn: the channels' queues fill together, and one read for all of `count` before
        # the next is begun would leave the others to overflow
        out = np.empty((len(channels), count), dtype=np.complex64)
        metas = [None] * len(channels)
        rate = self._now_rate or 0
        block = settings.device.ALIGNED_BLOCK
        if rate:
            block = min(block, max(1024, int(rate * 0.02)))
        for start in range(0, max(count, 1), block):
            if start and until is not None and until(False):
                raise ShortRead(np.empty(0, dtype=np.complex64), None)
            for k, ch in enumerate(channels):
                try:
                    m = self._read_into(out[k, start:start + block], left(), ch, 0, until)
                except err.Timeout:
                    raise err.Timeout(f"{type(self).NAME}: got {start} of {count} samples of channels "
                                      f"{list(channels)} in {timeout}s") from None
                metas[k] = joined(metas[k], m)
        rows = [[out[k], metas[k]] for k in range(len(channels))]
        while count:   # a channel that lost samples the others didn't is behind: bring it up to them
            start = max(m.index for _, m in rows)
            late = [k for k, (_, m) in enumerate(rows) if m.index < start]
            if not late:
                break
            for k in late:
                x, m = rows[k]
                early = offset_of(start, m.index, m.gaps, count)   # how many of the row's samples come before `start`
                more, tail = read(early, channels[k], skip_to=start if early == count else 0)
                x[:] = np.concatenate((x[early:], more))
                rows[k] = [x, realigned(m, early, tail)]
            if deadline is not None and time.monotonic() >= deadline and len({m.index for _, m in rows}) > 1:
                raise err.Timeout(f"{type(self).NAME}: channels {list(channels)} didn't line up in {timeout}s")
        metas = [m for _, m in rows]
        return (out, metas) if meta else out
    @overload
    def read_into(self, out: NDArray[np.complex64], timeout: float | None = None, meta: Literal[False] = False,
                  channel: int = 0, on_drop: Any = None) -> int: ...
    @overload
    def read_into(self, out: NDArray[np.complex64], timeout: float | None = None, *, meta: Literal[True],
                  channel: int = 0, on_drop: Any = None) -> tuple[int, RxMeta]: ...
    @overload
    def read_into(self, out: NDArray[np.complex64], timeout: float | None = None, meta: bool = False, channel: int = 0,
                  on_drop: Any = None) -> Any: ...
    def read_into(self, out, timeout=None, meta=False, channel=0, on_drop=None):
        """`read` into a complex64 array you own (filled completely). Returns its length, or (length, RxMeta)"""
        check_on_drop(on_drop)
        if out.dtype != np.complex64 or not out.flags.c_contiguous:
            raise TypeError("read_into needs a contiguous complex64 array")
        m = self._read_into(out, timeout, channel)
        gap_check(on_drop, out, m)
        return (len(out), m) if meta else len(out)
    def stream(self, count, timeout=None, meta=False, channel=0, flush=True, on_drop=None, latest=False, stop=None,
               cut=False):
        """Blocks of `count` samples, in a `with` block that starts receiving (and stops it after) when it wasn't:

            with sdr.stream(65536) as s:
                for x in s: ...

        flush: when already receiving, discard what was queued before the stream starts. on_drop: as `read`'s, for
        each block (an err.Dropped ends a `for` loop over the stream; call `s.read()` in a loop to carry on past one).
        latest: each block is the newest (see `read`), for a display that would rather skip than fall behind.
        stop: a `threading.Event` (anything with `is_set()`): the `for` loop ends soon after it is set, also while a block
        is being waited for (that partial block is discarded). Receiving a file that has ended (the `file` driver without
        `loop`), the loop ends too, after a last block of what was left, which is shorter.
        cut: end a block early where the frequency or rate changed inside it, and yield the rest as the next one, so each
        block has one of each (`RxMeta.freq`, `.rate`)"""
        check_on_drop(on_drop)
        return RxStream(self, count, timeout, meta, channel, flush, on_drop, latest, stop, cut, block=self._stream_block)
    def _stream_block(self, count, timeout, channel, latest, stop):
        """The next (samples, meta) for a `stream` loop, or None where it ends: `stop` was set, or the recording ran out"""
        ended = [False, False]   # [was over at the last empty wait, is over]

        def until(empty):
            if stop is not None and stop.is_set():
                return True
            if empty and self._rx_ended():
                ended[1] = ended[0]   # (once more after it is seen: what arrived just before it is still to be read)
                ended[0] = True
            return ended[1]

        if latest:
            self._skip_to_latest(count, (channel,) if np.isscalar(channel) else tuple(channel))
        try:
            if np.isscalar(channel):
                x = np.empty(count, dtype=np.complex64)
                m = self._read_into(x, timeout, channel, until=until)
                if self._trackers:
                    self._track_read((channel,), x[None], [m])
                return x, m
            x, metas = self._read_aligned(count, timeout, True, tuple(channel), until=until)
            if self._trackers:
                self._track_read(tuple(channel), x, metas)
            return x, metas
        except ShortRead as short:
            if not ended[1] or not np.isscalar(channel) or short.meta is None:
                return None
            return short.samples, short.meta
    def sweep(self, start, stop=None, step=None, count=65536, timeout=None, meta=False, channel=0, repeat=False,
              offset=0.0, skip=0, on_drop=None, retries=3, gain=None):
        """Step the receiver across frequencies, yielding (frequency, samples): `count` samples at each, all received
        after its retune and settling (`set_rx_freq(..., flush=True)`):

            for freq, x in sdr.sweep(88e6, 108e6, count=65536): ...          # start to stop (inclusive)
            for freq, x in sdr.sweep([162.4e6, 162.55e6], count=4096): ...   # or a list of frequencies

        step: Hz between steps (default: 80% of the sample rate, as a band's edges roll off). offset: tune this far
        above each frequency and shift the samples back, so the device's DC spike (its LO leaking through) lands
        `offset` Hz off the middle of each step's spectrum (below, at the top of the radio's range), not on it (the samples of an inverting chain stay mirrored,
        see `get_rx_inverted`). skip: samples to discard after each retune on top
        of the device's own settling (`caps.retune_settle`). repeat: sweep again and again, until the loop breaks.
        meta: yield (frequency, samples, RxMeta). on_drop: "raise" (as `read`'s), or "retry": capture a step again
        when samples were lost inside it, up to `retries` times, then raise err.Dropped. Starts receiving if it wasn't,
        and stops it again when the sweep ends (or the loop breaks).
        gain: what `set_rx_gain` takes, set once, after the first retune (a fraction is of the range there, where it
        follows the frequency: `caps.gain_follows_freq`); "auto" (or "auto-snr"): `find_gain` at each step. With `meta`, each step's
        `RxMeta.gain_db` is the total gain it was received at"""
        return _capture.sweep(self, start, stop, step, count, timeout, meta, channel, repeat, offset, skip, on_drop,
                              retries, gain)
    def find_gain(self, channel=0, count=65536, max_clip=_gain.MAX_CLIP, clip_level=_gain.CLIP_LEVEL, headroom_db=0.0, confirm=None,
                  timeout=None, skip=0, capture=None, goal="clip", report=False, knee_margin_db=6.0, near=None):
        """The highest receive gain at which the signal doesn't clip (or with goal="snr", the least below it with the
        best SNR), found by bisecting the gains the device can set (clipping only grows with gain), and set. Returns it
        as a fraction of the gain range:

            sdr.find_gain()                        # -> 0.62: channel 0's gain, now in effect
            sdr.find_gain(channel=[0, 1])          # -> {0: 0.62, 1: 0.71}: each channel's, from aligned reads

        At each step the gain is set (skipping its settling, `flush=True`), `skip` more samples are discarded, and
        `count` are read; a block clips when more than `max_clip` of its samples have I or Q at `clip_level` of full
        scale or beyond (`clip_fraction`). Where a DDC makes the rate (`ddc`), it counts the
        samples at full scale going into it too: a strong signal outside the band it keeps still overloads the converter, and
        its distortion lands inside. For a bursty signal (TDMA, WiFi, BLE...) `count` must span a burst: a window that misses
        them reads as clean. confirm: then read this many samples (default 4 * count) at the gain found, and step down
        while that clips. headroom_db: back off this much below the gain found.
        Channels whose gain is one setting (`caps.shared["gain"]`) get the gain at which none clips.
        The gain mode is set to "manual" (an AGC would undo it). Starts receiving if it wasn't, and stops it again; when
        already receiving, the channels must be among `rx_channels`. The result holds while the signal stays as it was.
        capture: also return this many samples received at the gain returned, as (gain, samples): if they clip, the gain
        is stepped down and they are read again. For several channels, samples are (channels, count).
        near: a gain (dB; for several channels, one for all or {channel: dB}) to start the search from, as the last one
        found on a nearby frequency (`sweep(gain="auto")` passes it): from there it widens (1, 2, 4... settings) until
        the gain that clips is bracketed, then bisects. Two or three reads where the result hasn't moved, instead of
        the ~log2(settings) of starting from the most gain.

        goal="snr": the gain that doesn't clip is a ceiling, not the aim. Past a point more gain buys no SNR: the noise
        that sets it comes from before the gain (the antenna, the front end) and grows with the signal, while what more
        gain does still grow is distortion (third-order products rise 3 dB for each dB), compression the clip test can't
        see, and LO leakage. So the noise floor is measured at gains up to the ceiling, the knee where the front end's
        noise takes over found (`gain.noise_knee`: `knee_margin_db` past it, 6 dB, is within 1 dB of the best SNR),
        and the least gain past it chosen; then, while anything grows faster than the gain from a few dB below
        (`gain.nonlinear_bins`), or the strong signals grow slower than it (`gain.compression`: a front end compressing,
        which saturates short of full scale and so never clips), it steps down, at most 12 dB (in two pairs of reads,
        so a burst is not taken for either). Where the ladder of gains already shows the strong signals compressing,
        the search starts from that step of it instead. A band one signal fills (its floor is the signal): a floor that
        stops rising at the top is compression, left out of the fit and a cap on the gain; a knee below the least gain
        measured shows nothing about the least gains (where a radio's noise figure worsens), so the gain is at least
        12 dB over the least.
        The floor is the median bin of the quietest part of each read (`gain.quiet_floor`: bursts don't raise it),
        leaving DC out; a signal that is always there over more than half the band reads as the floor. Where there are
        strong signals, their own SNR is the check on the knee: if it still grows past it (a busy band, or a radio whose
        floor the model misreads), the gain goes up to where it stops (`gain.plateau`: fitted, as one read's SNR moves
        a dB or two). Spurs of the radio's own (clocks, the ADC: they don't grow with the gain) are left out of that,
        and listed in `report`'s `spurs_hz`. On a radio with several
        stages, the splits of the gain chosen are compared, and the one with the least noise for the gain kept, if
        it beats the radio's own split by over 0.5 dB (`capture.best_split`: gain nearer the antenna lowers the
        noise figure, where the antenna's noise doesn't dominate); the split set is `report`'s `stages_db`. A later
        `set_rx_gain` puts the radio's own split back. DC offset and LO leakage don't go with gain: `report`'s `dc_db` says how
        strong they are, and `dc_correction` (or the radio's own, or tuning off the signal: `sweep(offset=)`)
        removes them (at over 10 dB, it says so in the log). It takes about a dozen reads of `count` more than
        goal="clip" (the clip search's reads serve as the floor's where they fall near the gains it wants).
        report: return a `gain.GainReport` (for several channels, one for each) instead of the fraction: the gain, the
        ceiling, and with goal="snr" the knee, the floors measured, the SNR given up, distortion and DC"""
        return _capture.find_gain(self, channel, count, max_clip, clip_level, headroom_db, confirm, timeout, skip, capture,
                                  goal, report, knee_margin_db, near)

    def read_available(self, channel=0, count=None):
        """What is queued for a channel now (up to `count`), without waiting: (samples, index of the first). Stops at a
        gap, so the samples are contiguous; the next call's index shows the jump. For relaying a stream (the remote
        server); `read` is the way to read one"""
        self._ensure_open("read_available")
        slot = self._slot(channel)
        ready = self._rx_wait(0, 0.0, slot=slot)
        if count is not None:
            ready = min(ready, int(count))
        if not ready:
            total, _ = self._rx_position(slot=slot)
            return np.empty(0, dtype=np.complex64), int(total)
        x, idx = self._rx_read(ready, slot=slot)
        return x, int(idx)

    def wait_available(self, timeout, channel=0, count=1):
        """Wait up to `timeout` seconds until a channel has `count` samples queued; returns how many are queued (fewer
        than `count`: the time ran out). For relaying a stream (the remote server) without polling; `read` is the
        way to read one"""
        self._ensure_open("wait_available")
        return self._rx_wait(count, timeout, slot=self._slot(channel))

    def flush(self, channel=None):
        """Discard the samples waiting to be read (of every streaming channel: they stay aligned); returns how many"""
        self._ensure_open("flush")
        n = 0
        for slot in range(len(self._rx_channels)):
            n += self._rx_flush(slot=slot)
        total, _ = self._rx_position()
        self._rxstate.discard_before(total)
        return n

    def _skip_to_latest(self, count, channels):
        """`read(latest=True)`: move the discard point up to the newest `count` samples, and past the last change of a
        setting (and its settling) of any of `channels`"""
        self._ensure_open("read")
        if not self._state["rx"]:
            self._rx_not_started()   # raises, unless it is (a remote viewer's state can be older than the server's)
        slot = self._slot(channels[0])
        self._rx_wait(0, 0.0, slot=slot)   # (a remote device takes what has arrived, changes too)
        total, _ = self._rx_position(slot=slot)
        self._rxstate.discard_before(self._rxstate.settled_after(total - count, channels, self._settle_samples()))

    def _settle_samples(self):
        """How many samples after a change may still be settling"""
        return int(self.caps.retune_settle * (self._now_rate or 0)) + int(self.caps.retune_samples)

    def _rx_lost(self):
        """Why the device is known to be gone (unplugged...), or None, saying what to do about it. A driver that can tell
        overrides it, so `read` raises err.Lost, not err.StreamStalled after `stall_timeout`"""
        return None

    def _rx_idle(self):
        """`read` got nothing for a moment: raise err.Lost / err.StreamStalled if the device is gone or stopped
        delivering (a device without its own watchdog, as a remote one, checks here)"""

    def _slot(self, channel):
        try:
            return self._rx_channels.index(channel)
        except ValueError:
            raise err.InvalidValue(f"channel {channel} isn't streaming (start_rx(channels=...) has {self._rx_channels})") from None

    def _rx_not_started(self):
        """`read` found the device not receiving: raise err.NotStreaming, or return when it turns out to be (a remote
        viewer's state can be older than the server's)"""
        raise err.NotStreaming(f"{type(self).NAME} isn't receiving (call start_rx(), or use stream())")

    def _rx_ended(self):
        """No more samples will come after those queued (a recording that has ended)"""
        return False

    def _read_into(self, out, timeout, channel, skip_to=0, until=None):
        """Fill `out` with a channel's next samples and return their RxMeta. skip_to: discard what comes before it.
        until: asked after each wait (with whether nothing arrived); True gives up, raising `ShortRead` with what there is"""
        self._ensure_open("read")
        self._check_channel("rx", channel)
        slot = self._slot(channel)
        count = len(out)
        deadline = None if timeout is None else time.monotonic() + timeout
        got, first, gaps, discarded = 0, None, [], 0
        state = self._state
        tick = settings.device.READ_SLICE
        while got < count:
            if not state["rx"]:
                self._rx_not_started()
            left = None if deadline is None else deadline - time.monotonic()
            try:
                n, idx = self._rx_read_into(out[got:], tick if left is None else max(0.0, min(tick, left)), slot)
                if n == 0:
                    self._rx_idle()
            except err.Lost as exc:   # the end of the stream: what this read had goes with the error, as read returns it
                self._finish(out[:got], channel)
                exc.samples = out[:got].copy()
                exc.meta = self._meta(first, got, channel, gaps, discarded) if got else None
                raise
            if until is not None and got + n < count and until(not n):
                if n:   # (given up with these just read: they are for the next read, were there one)
                    got += n
                    first = int(idx) if first is None else first
                    self._rxstate.handed_out(channel, int(idx) + n)
                self._finish(out[:got], channel)
                raise ShortRead(out[:got].copy(),
                                self._meta(first, got, channel, gaps, discarded) if got else None)
            if n == 0:
                if deadline is not None and time.monotonic() >= deadline:
                    raise err.Timeout(f"{type(self).NAME}: got {got} of {count} samples in {timeout}s")
                continue
            n, idx, skipped = self._rxstate.accept(out, got, n, int(idx), channel, skip_to, gaps)
            discarded += skipped
            if not n:
                continue
            if first is None:
                first = idx
            got += n
        self._finish(out, channel)
        return self._meta(first if first is not None else self._rxstate.expected(channel), count, channel, gaps, discarded)

    def _finish(self, out, channel):
        """What `read` does to the samples it returns: `dc_correction`, `spectrum_inversion`"""
        if not len(out):
            return
        if self.dc_correction:
            self._rxstate.remove_dc(out, channel, self._now_rate)
        if self.spectrum_inversion and self.get_rx_inverted(channel):
            np.conjugate(out, out=out)

    def _meta(self, first, count, channel, gaps, discarded):
        meta = self._rxstate.meta(first, count, channel, gaps, discarded, rate=self._now_rate, freq=self._now_freq,
                                  position=lambda: self._read_position(self._slot(channel)))
        seen = self.take_rx_overload((channel,), "read")
        if seen is None:
            return meta
        if seen[0] > settings.native.OVERLOAD_WARN and not self._overload_warned:
            self._overload_warned = True
            self.log.warning("the converter is overloaded: %.2g%% of its samples are at full scale (a strong signal, maybe "
                             "outside the band you receive): lower the gain (`find_gain`)", 100 * seen[0])
        return dataclasses.replace(meta, overload=seen[0])

    def _read_position(self, slot):
        """`_rx_position` for the RxMeta of a block just read (a driver whose read gave it already keeps it)"""
        return self._rx_position(slot=slot)

    def _rx_mark(self):
        """Where the receive stream is before a setting is sent to the hardware (None: not receiving). The change is
        marked there, not where the driver's call returns: a call can block for a long time (~130 ms for a bladeRF's
        cross-band retune) while samples keep arriving, and those are already at, or settling to, the new setting"""
        return self._rx_position()[0] if self._state["rx"] else None

    def _note(self, kind, value, channel, flush, channels=None, at=None):
        """A receive setting changed (for `channels`, default `channel`): mark where in the stream (`at`: the position
        `_rx_mark` took before the hardware call; default now), and skip the settling with flush, counted from now"""
        if not self._state["rx"]:
            return
        total, _ = self._rx_position()
        mark = total if at is None else min(at, total)
        for ch in (channels if channels is not None else (channel,)):
            if ch in self._rx_channels:
                self._rxstate.record(mark, kind, value, ch)
        if flush:
            for slot in range(len(self._rx_channels)):
                self._rx_flush(slot=slot)
            self._rxstate.discard_before(total + self._settle_samples())

    def _tuned(self, kind, value, dirs, channel, flush, at=None):
        """Record a frequency or rate for every (direction, channel) it changed, per caps.shared[kind]: "channel" (just
        that one), "direction" (all channels of the direction), "device" (everything); mark the receive stream"""
        shared = self.caps.shared.get(kind, "channel")
        hit = {}
        for d in dirs:
            chans = range(self.caps.channels.get(d, 1) or 1) if shared in ("direction", "device") else (channel,)
            hit[d] = tuple(chans)
            for ch in chans:
                self._tuning[(kind, d, ch)] = value
        if kind == "freq":
            self._now_freq = self._tuning.get(("freq", "rx", 0), self._now_freq)
        if "rx" in hit:
            self._note(kind, value, channel, flush, hit["rx"], at)

    def _hooked(self, direction, dirs, kind):
        """The directions whose hook a tuning call runs: the one asked for. With none asked for (both) and one synthesizer
        or clock for both, just "rx": its hook tunes the device (tx's would only call it again)"""
        if direction is not None:
            return (direction,)
        return ("rx",) if len(dirs) > 1 and self.caps.shared.get(kind) == "device" else dirs

    def _tuned_directions(self, direction, channel, kind):
        """The directions a tuning call acts on (and checks its channel): both for None, or when `kind` is shared
        by the whole device"""
        if direction is None or self.caps.shared.get(kind) == "device":
            dirs = tuple(d for d in _caps.DIRECTIONS if self.caps.channels.get(d)) or ("rx",)
        else:
            dirs = (self._direction(direction, 0),)
        for d in dirs:
            self._check_channel(d, channel)
        return dirs

    # ------------------------------------------------------------------ transmitting
    def write(self, samples, timeout=None, channel=None):
        """Queue samples (complex, full scale +-1) for transmission, after `start_tx`. Blocks while the queue is full,
        up to `timeout` seconds for the whole call (None: until all are queued). Returns how many (per channel) were
        queued: fewer when the time ran out, or `stop_tx` or `close` (from another thread) ended the stream. A queue
        that takes nothing for `stall_timeout` seconds raises err.StreamStalled (err.Lost: the device is gone).
        channel: one of `tx_channels` (default: the stream's only one), or several with a (channels, n) array: those
        rows go out sample for sample together. After a short count, carry on from it (`samples[:, n:]`): a channel
        that had queued more than that isn't sent those again"""
        self._ensure_open("write")
        if not self.caps.channels.get("tx"):
            raise err.NotSupported(f"{type(self).NAME} can't transmit")
        if not self._state["tx"]:
            raise err.NotStreaming("write() needs start_tx() first")
        chans = self._tx_channels if channel is None else ((channel,) if np.isscalar(channel) else tuple(channel))
        x = np.asarray(samples, dtype=np.complex64)
        if x.ndim == 1:
            x = x[None]
        if x.ndim != 2 or len(x) != len(chans):
            raise ValueError(f"write {len(chans)} channel(s) {chans}: give a ({len(chans)}, n) array (or 1-D for one)")
        try:
            slots = [self._tx_channels.index(c) for c in chans]
        except ValueError:
            raise err.InvalidValue(f"channels {chans}: start_tx(channels=...) has {self._tx_channels}") from None
        return self._txstate.write(x, slots, timeout, put=self._tx_write, check=self._tx_check,
                                   transmitting=lambda: self._state["tx"], gone=self._tx_gone, stall=self.stall_timeout,
                                   rate=lambda: self.get_tx_sample_rate(self._tx_channels[slots[0]]) or self._now_rate,
                                   name=type(self).NAME)

    def _tx_gone(self, exc):
        """A transmit stream stalled: raise err.Lost instead of `exc` when the device is known to be gone"""
        why = self._rx_lost()
        if why:
            raise err.Lost(f"{type(self).NAME}: {why}") from exc
    def get_tx_stats(self, channel=None):
        """The transmit stream's counts for a channel (default: its first): written, sent, underruns, pending..."""
        slot = 0 if channel is None else self._tx_channels.index(channel)
        return self._tx_stats(slot=slot)

    def _channel_list(self, direction, channels):
        chs = (int(channels),) if np.isscalar(channels) else tuple(int(c) for c in channels)
        if not chs or len(set(chs)) != len(chs):
            raise err.InvalidValue(f"{direction} channels {channels}: one or more, each once")
        for ch in chs:
            self._check_channel(direction, ch)
        return chs

    # --- receive hooks: a driver with its own queue overrides these (see NativeDevice); the defaults use get_samples.
    # `slot` is the k-th of rx_channels; the defaults serve channel 0 only
    def _rx_read_into(self, out, timeout, slot=0):
        """Wait up to `timeout` seconds for len(out) samples, then move up to that many into `out`:
        (how many, index of the first). A driver with a queue of its own does this in one call (see NativeDevice)"""
        self._rx_wait(len(out), timeout, slot=slot)
        x, idx = self._rx_read(len(out), slot=slot)
        out[:len(x)] = x
        return len(x), idx
    def _rx_take_in(self):
        """Queue here what has arrived (`_get_samples`)"""
        self._rxstate.queue.append(self._get_samples())
    def _rx_take_all(self):
        """Take everything queued of the first channel (`get_samples`): (samples, index of the first)"""
        self._rx_take_in()
        return self._rx_read(len(self._rxstate.queue))
    def _rx_wait(self, count, timeout, slot=0):
        """Wait up to `timeout` seconds for `count` samples; returns how many are ready. What has already arrived
        counts, even with a `timeout` of 0 (`wait_available` and `read(latest=True)` rely on it)"""
        deadline = time.monotonic() + timeout
        while True:
            self._rx_take_in()
            ready = len(self._rxstate.queue)
            if ready >= count or time.monotonic() >= deadline:
                return ready
            time.sleep(0.001)
    def _rx_read(self, count, slot=0):
        """(up to `count` samples, index of the first)"""
        return self._rxstate.queue.take(count)
    def _rx_position(self, slot=0):
        """(index the next sample to arrive gets, seconds since the device last delivered or None). Samples that have
        arrived come before that index, read yet or not: a retune is marked there"""
        with contextlib.suppress(err.Lost, err.StreamStalled):   # (the next read says so)
            self._rx_take_in()
        return self._rxstate.queue.end, None
    def _rx_flush(self, slot=0):
        """Discard what is queued; returns how many"""
        return self._rxstate.queue.skip(len(self._get_samples()))

    # --- Helpers/Utils --- #
    def _invalid(self, msg):
        """An out-of-range value: a warning (it is clamped), or with `strict` an error"""
        if self.strict:
            raise err.InvalidValue(msg.split(": using ")[0])   # (nothing is used: it isn't clamped)
        warn.InvalidValue(msg)

    def _within(self, value, ranges, label, refuse=False):
        """`value` held to the outer limits of `ranges` (a warning, or with `strict` an error, when it is moved).
        refuse: an error whatever `strict` says. Not a finite number: always an error"""
        self._finite(value, label)
        lo, hi = min(r.lo for r in ranges), max(r.hi for r in ranges)
        if refuse and not lo <= value <= hi:
            raise err.InvalidValue(f"{label} {value:,.0f} is out of {type(self).NAME}'s range, {lo:,.0f} to {hi:,.0f}")
        if value < lo:
            self._invalid(f"{label} must be greater than {lo:,}")
            return lo
        if value > hi:
            self._invalid(f"{label} must be less than {hi:,}")
            return hi
        return value

    def _finite(self, value, label):
        """`err.InvalidValue` for nan or infinity, which no range check catches and no radio can be given"""
        if not math.isfinite(value):
            raise err.InvalidValue(f"{label} must be a finite number, not {value}")

    def _ppm_scale(self):
        return 1.0 + self._ppm * 1e-6

    def _direction(self, direction, channel):
        d = str(direction).lower()
        if d not in _caps.DIRECTIONS:
            raise ValueError(f"direction is 'rx' or 'tx', not {direction!r}")
        self._check_channel(d, channel)
        return d

    def _check_channel(self, direction, channel):
        if channel == 0:
            return
        n = self.caps.channels.get(direction, 0)
        if not 0 <= channel < n:
            raise err.InvalidValue(f"{type(self).NAME} has {n} {direction.upper()} channel(s); there is no channel {channel}")

    def _clamp_gain(self, gain, label, step, lo, hi):
        """Round `gain` down to a multiple of `step` and clamp it to [lo, hi], warning if changed"""
        self._finite(gain, f"{label} gain")
        if step:
            if gain % step:
                if not _gain.rounding_is_quiet():   # (find_gain sets totals a split may round)
                    self._invalid(f"{label} gain must be a multiple of {step}")
                gain -= gain % step # default to lowering gain to next valid value
        # (a hair outside is the limit, not a mistake: a radio's float32 limits, -4.699999809265137, written as -4.7)
        if gain < lo:
            if lo - gain > 1e-5:
                self._invalid(f"{label} gain must be greater than {lo}")
            gain = lo
        elif gain > hi:
            if gain - hi > 1e-5:
                self._invalid(f"{label} gain must be less than {hi}")
            gain = hi
        return gain

    def _check_gain(self, gain, direction):
        """Validate a total ("rx"/"tx") gain against the device's overall limits"""
        span = self.caps.gain_range(direction)
        return self._clamp_gain(gain, direction.upper(), None, span.lo, span.hi)

    def _set_gain_stage(self, direction, stage, gain, setter, channel=0):
        """For devices to build their own per-stage gain setters on. direction: "rx" or "tx".

        A device exposes whatever stages its hardware has, under its own names, e.g.

            def set_rx_mixer_gain(self, gain=None):
                return self._set_gain_stage("rx", "MIXER", gain, self._set_rx_mixer_gain)

        Handles the open check, the device's default, validation against the stage's limits declared
        in its caps, and then calls `setter(validated_gain, channel=channel)`. Returns the gain that was set: what
        `setter` returns, in dB, where the hardware chose another (None: the one it was given). While receiving, a
        receive stage set on its own is marked in the stream, as the total is (`RxMeta.events`).
        A stage the driver lists `values` for (uneven steps) snaps to the nearest of them.
        """
        label = f"{direction.upper()} {stage}".replace("_", " ")
        self.log.trace("set_%s_%s_gain(%s)", direction, stage.lower(), gain)
        self._ensure_open(f"set_{direction}_{stage.lower()}_gain")
        if direction == "tx" and not self.caps.channels.get("tx"):
            raise err.NotSupported(f"{type(self).NAME} can't transmit")   # (a radio that can't, or `disable_tx`)
        spec = self.caps.stage(direction, stage)
        if spec is None:
            raise err.NotSupported(f"{type(self).NAME} has no {label} gain stage")
        if gain is None:
            gain = spec.default
        gain = self._clamp_gain(gain, label, spec.step, spec.min, spec.max)
        if spec.values:
            gain = min(spec.values, key=lambda v: abs(v - gain))
        busy = self._gain_busy
        at = None if busy or direction != "rx" else self._rx_mark()
        self._gain_busy = True
        try:
            actual = setter(gain, channel=channel)
        finally:
            self._gain_busy = busy
        if actual is not None:
            gain = float(actual)
        self._gain_values.setdefault((direction, channel), {})[stage] = gain
        if direction == "rx" and not busy:
            self._note("gain", gain, channel, False, at=at)
        return gain

    def _ensure_open(self, name):
        if not self._state["open"]:
            raise err.NotOpen(f"Cannot call `{name}` when device isn't open")

    # --- Defined in child classes --- #
    def _open(self, *args, **kwargs):
        raise NotImplementedError()
    def _close(self):
        raise NotImplementedError()

    def _start_rx(self):
        raise NotImplementedError()
    def _stop_rx(self):
        raise NotImplementedError()
    def _get_samples(self) -> np.ndarray:
        raise NotImplementedError()

    def _start_tx(self):
        pass
    def _stop_tx(self):
        pass

    def _set_rx_sample_rate(self, rate, channel=0) -> "float | None":
        """Set the receive sample rate; return the rate the hardware chose (None: the one asked for). Where rx and tx
        share one clock it sets both"""
        ...
    def _set_tx_sample_rate(self, rate, channel=0) -> "float | None":
        """Set the transmit sample rate. By default, where rx and tx share one clock, the receive hook's"""
        if self.caps.shared.get("rate") == "device":
            return self._set_rx_sample_rate(rate, channel)
        raise err.NotSupported(f"{type(self).NAME} can't transmit")
    def _set_rx_freq(self, freq, channel=0):
        """Tune the receiver (and the transmitter too, where they share one synthesizer)"""
        ...
    def _set_tx_freq(self, freq, channel=0):
        """Tune the transmitter. By default, where rx and tx share one synthesizer, the receive hook's"""
        if self.caps.shared.get("freq") == "device":
            return self._set_rx_freq(freq, channel)
        raise err.NotSupported(f"{type(self).NAME} can't transmit")

    def _set_rx_gain(self, gain, channel=0):
        return self._set_total_gain("rx", gain, channel)

    def _set_tx_gain(self, gain, channel=0):
        return self._set_total_gain("tx", gain, channel)

    def _regain(self, asked, channel=0):
        """For a driver whose receive gain ranges depend on the frequency (`caps.gain_follows_freq`), called by its tuning
        hook after a retune moved them: `caps` is read again, and each stage of `asked` ({stage: dB the program asked
        for}) gets that, as near as the new range allows"""
        self._forget_caps()
        for stage, gain in asked.items():
            spec = self.caps.stage("rx", stage)
            setter = getattr(self, f"_set_rx_{stage.lower()}_gain")
            self._set_gain_stage("rx", stage, min(max(gain, spec.min), spec.max), setter, channel)

    def _set_total_gain(self, direction, gain, channel=0):
        """Set every stage of a direction: their defaults ("default"), or `_split_gain`'s share of a total.
        Returns {stage (lower case): gain}"""
        d = direction
        stages = self.caps.gains[d]
        if not stages:
            raise err.NotSupported(f"{type(self).NAME} has no {d.upper()} gain stages")
        shares = {n: s.default for n, s in stages.items()} if gain == "default" else self._split_gain(gain, d)
        out = {}
        for name, value in shares.items():
            setter = getattr(self, f"_set_{d}_{name.lower()}_gain")
            out[name.lower()] = self._set_gain_stage(d, name, value, setter, channel)
        return out

    def split_rx_gain_db(self, total):
        """How a total receive gain [dB] is shared between the stages: `_split_gain`'s answer, {stage: gain}"""
        return self._split_gain(total, "rx")
    def split_tx_gain_db(self, total):
        """How a total transmit gain [dB] is shared between the stages: {stage: gain}"""
        return self._split_gain(total, "tx")

    def _split_gain(self, total, direction):
        """How a total gain is shared between a direction's stages: {stage: gain}, chosen from every combination the
        stages allow. Stages in GAIN_RESERVE stay at their least unless the others can't come within their finest
        step of `total`. Then: the sum nearest `total` (not above it when there is a choice), and the stages as evenly
        loaded as possible: each the same fraction of its range, or (GAIN_BALANCE = "db") the same number of dB.
        A tie goes to the stage nearer the antenna (the first listed), which keeps the noise figure down"""
        d = direction
        stages = self.caps.gains[d]
        reserve = frozenset(n for n in type(self).GAIN_RESERVE.get(d, ()) if n in stages)
        return dict(_gain.split(tuple(stages.items()), reserve, type(self).GAIN_BALANCE == "db", total, type(self).NAME))

    # --- a DDC on the receive stream (NativeDevice's): none here --- #
    def _rx_ddc_rates(self, caps):
        """The receive rates with a DDC's ([Range]), or None: `caps.rx_rates`"""
        return None
    def _rx_ddc_for(self, rate):
        """The hardware rate a DDC makes receive rate `rate` from, or None (the hardware makes it, or nothing can)"""
        return None
    def _rx_ddc_wanted(self, rate, source):
        """Before the hardware's rate is set: a DDC from `source` to `rate` from now on (rate None: none). Returns what it
        was, as the arguments to give it back if the hardware refuses the rate (None: nothing to give back)"""
    def _rx_ddc_made(self):
        """The rate the DDC makes (once the hardware's rate is set)"""
        return self._now_rate
    def set_rx_overload_level(self, level):
        """What counts as full scale in the input of a DDC: `level` of it (`find_gain`'s clip_level)"""
    def take_rx_overload(self, channels, who="find_gain"):
        """The share of each of `channels`' input at full scale since `who` last asked, as a DDC took it (what its output
        can't show: a strong signal outside its band still overloads the converter), or None: the samples read are the
        input. `find_gain` counts that as clipping, and `read` reports it (`RxMeta.overload`)"""
        return None

    def _set_bias_t(self, bias):
        raise err.NotSupported(f"{type(self).NAME} has no bias tee")

    def _capabilities(self, caps):
        """Refine `caps` (from CAPS) for the attached unit: return it, or a new one. Called once open"""
        return caps
    def _set_gain_mode(self, direction, mode, channel=0):
        raise err.NotSupported(f"{type(self).NAME} has no gain modes")
    def _set_bandwidth(self, direction, bandwidth, channel=0):
        """Set the analog filter; return the bandwidth the hardware chose (None: the one asked for)"""
        raise err.NotSupported(f"{type(self).NAME} has no adjustable filter")
    def _sensors(self, channel):
        """{name: value} of the sensors, for `sensors`"""
        return {}
    def _get_time(self):
        """The device's time [s] (`caps.hardware_time`)"""
        raise NotImplementedError
    def _set_time(self, seconds, at_pps):
        """Set it (`caps.hardware_time`)"""
        raise NotImplementedError
    def _get_antenna(self, direction, channel=0):
        """The antenna port the radio is on, by `caps.antennas`' name (None: not known)"""
    def _get_bandwidth(self, direction, channel=0):
        """The analog filter's bandwidth [Hz] as the radio has it (None: not known)"""
    def _set_antenna(self, direction, name, channel=0):
        raise err.NotSupported(f"{type(self).NAME} has no antenna selection")
    def _set_clock_source(self, name):
        raise err.NotSupported(f"{type(self).NAME} has no clock source selection")
    def _set_rx_channels(self, channels):
        """Choose the channels the receive stream carries (a driver with more than one)"""
        raise err.NotSupported(f"{type(self).NAME} streams only channel 0")
    def _set_tx_channels(self, channels):
        raise err.NotSupported(f"{type(self).NAME} transmits only channel 0")
    def _tx_write(self, samples, timeout, slot=0):
        """Queue complex64 samples for the slot-th transmit channel; return how many were queued"""
        raise err.NotSupported(f"{type(self).NAME} has no transmit path")
    def _tx_check(self):
        """Raise if transmitting has failed"""
    def _tx_drain(self):
        """Wait until what was written has been transmitted: the queues first (as `_tx_stats` counts them), then what is
        beyond them (`_tx_unsent`)"""
        try:
            stats = [self._tx_stats(slot=k) for k in range(len(self._tx_channels))]
        except err.NotSupported:   # a device that counts nothing has no queue to wait for
            return
        rate = self.get_tx_sample_rate(self._tx_channels[0]) or self._now_rate
        stall = self.stall_timeout or settings.tx.STALL
        left, moved = None, time.monotonic()
        while True:
            self._tx_check()
            # (channels go out together: with one queue empty, what the others hold has nothing to go with)
            pending = min(s.get("pending", 0) for s in stats)
            if not pending:
                break
            now = time.monotonic()
            if pending != left:
                left, moved = pending, now
            elif now - moved > stall + min(pending, settings.tx.BLOCK) / rate:
                raise err.StreamStalled(f"{type(self).NAME} stopped transmitting with {pending} samples still to send")
            time.sleep(0.005)
            stats = [self._tx_stats(slot=k) for k in range(len(self._tx_channels))]
        written = max(s.get("written", 0) for s in stats)
        if written:
            time.sleep(self._tx_unsent(written) / rate + self.TX_TAIL_SECONDS)
    def _tx_unsent(self, written):
        """The most samples that may still be on their way to the air once the queues are empty, of `written`"""
        return min(self.TX_IN_FLIGHT, written)
    def _tx_stats(self, slot=0):
        raise err.NotSupported(f"{type(self).NAME} has no transmit statistics")
