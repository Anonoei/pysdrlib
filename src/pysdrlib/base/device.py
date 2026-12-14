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
import inspect
import time
from types import MappingProxyType
from typing import Any

import numpy as np

from .. import _env, logger
from .. import err, units
from . import caps as _caps
from . import gainsearch as _capture
from . import gain as _gain
from . import track as _track
from . import lifetime
from . import settings
from .rxstate import RxState
from .tx import TxState
from ._device_tuning import _Tuning
from ._device_gain import _Gain
from ._device_controls import _Controls
from ._device_info import _Info
from ._device_stream import _Stream
from ._device_events import _Events
from ._device_hooks import _Hooks

def _stage_setter(cls, direction, stage, spec, name):
    hook = f"_set_{direction}_{stage.lower()}_gain"

    def check(self):
        apply = getattr(self, hook, None)
        if apply is None:
            raise NotImplementedError(f"{type(self).__name__} declares a {direction.upper()} {stage} gain stage but has no {hook}")
        self._ensure_open(name)
        return apply

    if direction == "tx":
        def setter(self, gain=None, channel=0, after_queued=False):
            apply = check(self)
            self._check_channel(direction, channel)
            self._after_queued(after_queued, name)
            return self._set_gain_stage(direction, stage, gain, apply, channel)
    else:   # (only a transmitter has samples queued to wait for)
        def setter(self, gain=None, channel=0):
            apply = check(self)
            self._check_channel(direction, channel)
            return self._set_gain_stage(direction, stage, gain, apply, channel)

    steps = f" in {spec.step} dB steps" if spec.step else ""
    default = f" (default {spec.default})" if spec.default is not None else ""
    setter.__name__ = name
    setter.__qualname__ = f"{cls.__qualname__}.{name}"
    wait = " `after_queued`: wait until the samples already written have gone out first (`set_tx_freq`)." if direction == "tx" else ""
    setter.__doc__ = (f"{direction.upper()} {stage} gain [dB], {spec.min}-{spec.max}{steps}{default}. None: the default. "
                      f"`channel`: which channel's.{wait} Returns the gain set")
    _gain.GENERATED_SETTERS.add(setter)
    return setter

class Device(_Tuning, _Gain, _Controls, _Info, _Stream, _Events, _Hooks):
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
    # The transmit pipeline, the same three delays on every radio (`tx_pipeline` adds them up at the rate set): the queue
    # `write` fills (TX_BUFFER_SECONDS: how much it may queue ahead of the radio before it blocks), what the vendor library
    # and USB hold once it is empty (TX_IN_FLIGHT samples), and what a partly filled transfer waits beyond that
    # (TX_TAIL_SECONDS). `stop_tx(drain=True)` waits for all three
    TX_BUFFER_SECONDS = 0.25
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
        self.strict = _env.flag("PYSDRLIB_STRICT")   # out-of-range values raise err.InvalidValue instead of being clamped, and a call that changes nothing (start of what is started...) raises too
        self.dc_correction = False  # remove the DC offset (a slow running mean) from what `read` returns
        self.spectrum_inversion = False   # put a mirrored spectrum right: conjugate what `read` returns of such a channel
        self._init_events()
        self.tx_quality = "quiet"   # see `set_tx_quality`
        self._tx_calibrated = {}    # tx channel -> the frequency its transmitter was last calibrated at (`calibrate_tx`)
        self._ppm = 0.0
        self._ppm_accuracy = None   # how well _ppm is known [ppm] (None: not known)
        self._level_cal = {}        # rx channel -> level calibration (see set_level_calibration)
        self._gain_values = {}      # (direction, channel) -> {stage: gain}
        self._gain_mode = {}        # (direction, channel) -> mode
        self._bandwidth = {}        # (direction, channel) -> Hz
        self._antenna = {}          # (direction, channel) -> name
        self._port_found = {}       # (direction, channel) -> the port the radio was on before any was selected
        self._rx_at = None          # in `_start_rx`: the device time the stream is to start at (`start_rx(at=)`)
        self._tx_at = None          # in `_start_tx`: the same for `start_tx(at=)`
        self._tx_by_host = False    # `measure_tx_start_latency`: `start_tx(at=)` by the computer's clock, on a radio that has its own
        self._queued_start = 0.0    # (monotonic) until when a timed start stays queued in the radio (`START_STAYS_QUEUED`)
        self._antenna_chosen = set()   # (direction, channel) whose port the program chose: not picked by frequency
        self._notched = False       # notches are in the driver
        self._digital_db = 0.0      # [dB] the gain after the radio, in software (`set_rx_digital_gain`)
        self._notches = []          # [(frequency over the air, width)] taken out of the stream (`add_rx_notch`)
        self._rx_offset = 0.0       # [Hz] the receive stream is centred above the frequency the hardware is tuned to (`set_rx_offset`)
        self._lo_offset = 0.0       # [Hz] how far below the stream's centre the LO is to be kept (`set_rx_lo_offset`; 0: not)
        self._overload_warned = False   # (`read` has said that the converter is overloaded, this stream)
        self._overload_stale = set()   # channels whose next `RxMeta.overload` counted samples a flushed change skipped
        self._tuning = {}           # (kind "freq"/"rate", direction, channel) -> value set (nominal)
        self._clock_source = None
        self._settings = {}         # (name, channel) -> value
        self._chains = None   # chains given with set_chains (None: the driver's own, or a server's frontends file)
        self._ports = None   # {name: caps.Port} given with set_ports (None: none named)
        self._description = None   # given with set_description (or a server's frontends file)
        self._info = {}       # set_station
        self._tx_disabled = False   # disable_tx
        self._gain_table = []    # set_gain_table (`station.GainPoint`s)
        self._level_table = []   # set_level_table (`station.LevelPoint`s)
        self._rx_order = None   # the order the hardware is asked for several channels in (see set_rx_order)
        self._caps = None
        self._caps_open = False
        self._usb_speed = None      # the USB link's Mbit/s, once known (`base.usb`)
        self._trackers = {}         # channel -> `track.Tracker` (gain mode "track" or "track-clip")
        self._tx_held_until = None  # time.time() until which a host-timed `start_tx(at=)` holds the transmit queue back
        self._tuned_at = None       # time.monotonic() of the last retune made while not receiving (its settling may run into the next start)
        self._gain_seen = {}        # channel -> the total gain at the end of the last block `read(at_gain=)` gave
        self._control_rev = 0       # controls set so far (`controls_revision`)
        self._headroom = {}         # channel -> the headroom a tracking mode is given (`set_rx_gain_headroom`)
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
        software DDC for receive rates the hardware can't make (`NativeDevice.ddc`). strict=True: a value out of range
        raises `err.InvalidValue` rather than being clamped with a warning (`Device.strict`; the default is on when
        `PYSDRLIB_STRICT` is set)"""
        if self._state["open"]:
            self._misuse("Device is already open!", err.Busy)
            return
        strict = kwargs.pop("strict", None)
        if strict is not None:
            self.strict = bool(strict)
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
    def initialize(self, freq=None, rate=None, rx_gain=None, tx_gain=None, lo_offset=None, gain_seconds=None, headroom_db=None,
                   exact_rate=False):
        """Tune the receiver (and the transmitter, where it has its own synthesizer) to `freq` and `rate`, and set the gains.
        Each gain is what `set_rx_gain` takes (a fraction, `units.dB(30)` or, to receive, "auto" or "auto-clip"), None (the defaults), or
        a receive gain mode kept (`set_rx_gain_mode`: "agc", "track" or "track-clip"), or
        a dict of stages, `{"IF": units.dB(16), "BB": 0.5}` (see `rx_gain_stages()`; a stage not named keeps the device's).
        exact_rate: as `set_rx_sample_rate(exact=)`: a rate the radio can only come near raises (the frequency is set by then).
        lo_offset: `set_rx_lo_offset` [Hz], set before a gain is searched for (the search is of what the radio then reads).
        gain_seconds, headroom_db: how long each look of a gain search is, and how far below the gain found to stay, for
        "auto", "auto-clip", "track" and "track-clip" (`find_gain`, `set_rx_gain_mode`)
        Returns channel 0's `get_rx_context()`: the frequency, rate, gains and port in effect"""
        self.log.trace("initialize(freq=%s, rate=%s, rx_gain=%s, tx_gain=%s)", freq, rate, rx_gain, tx_gain)
        self._ensure_open("initialize")
        freq = self.set_rx_freq(freq)
        rate = self.set_rx_sample_rate(rate, exact=exact_rate)
        can_tx = type(self).CAN_TRANSMIT and bool(self.caps.channels.get("tx"))   # (this unit, as opened, may not)
        if can_tx and self.caps.shared.get("freq") != "device":   # a transmitter of its own
            self._tune_freq(freq, "tx", 0, False)   # (held: its chain may not reach where the receiver's does)
        if can_tx and self.caps.shared.get("rate") != "device":
            # (a receive rate made by a DDC may be below any the transmitter has, which has no DDC: it runs at the lowest)
            low = min((r.lo for r in self.caps.rates), default=rate) if self.caps.rx_rates else rate
            self._tune_rate(max(rate, low), "tx", 0, False)
        auto = isinstance(rx_gain, str) and rx_gain in _capture.AUTO   # measured once the radio is set up
        kept = rx_gain if isinstance(rx_gain, str) and rx_gain in units.GAIN_MODES else None   # a mode, set after
        _track.check_search("track" if auto else kept or "manual", gain_seconds, headroom_db)   # (only a search takes them)
        self._initial_gain("rx", None if auto or kept else rx_gain)
        if lo_offset is not None:   # (before a gain is searched for: it is of what the radio then reads)
            self.set_rx_lo_offset(lo_offset)
        if can_tx:
            self._initial_gain("tx", tx_gain)
        if kept:
            self.set_rx_gain_mode(kept, **_track.search_args(kept, gain_seconds, headroom_db))
        if auto:
            self.find_gain(goal=_capture.AUTO[rx_gain], **_track.search_args(None, gain_seconds, headroom_db))
        return self.get_rx_context()

    def _initial_gain(self, d, gain):
        """Set a direction's gain from initialize's argument"""
        if isinstance(gain, dict):
            for stage, value in gain.items():
                self._set_gain(value, d, stage, 0, False)
        else:
            self._set_gain(gain, d, None, 0, False)

    def close(self):
        """Disconnect from device, stopping what is streaming first. Closing a device that is closed does nothing"""
        self.log.trace("close()")
        if not self._state["open"]:
            return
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
        `timeout` has to cover it. Any other radio starts by the computer's clock instead (`time.time()`: `at` is
        seconds since 1970): the call returns when it starts, which the extension times to the microsecond, early by what the
        radio took to deliver its first samples last time (`rx_start_latency`: the first start has none to allow, so it is
        a few milliseconds late at most), within what the computer's clock and the USB's timing allow, not to the sample.
        `start_rx_at(at)` is `start_rx(at=at)`. A USRP can't cancel one: after a `stop_rx` before its time, the next stream starts only
        then (a new `at` before it raises `err.Busy`; closing the device clears it). While receiving it changes nothing (a warning); asking for other ports than the stream's then raises
        `err.InvalidValue`: `stop_rx` first"""
        if self._state["rx"]:
            self._refuse_other_ports("rx", ports, channels)
            self._misuse("Device is already receiving!", err.Busy)
            return
        self.log.trace("start_rx(%s, ports=%s, at=%s)", channels, ports, at)
        self._ensure_open("start_rx")
        if at is not None:
            at = self._check_start_time(at, "start_rx", self.caps.timed_start)
        soft = at is not None and not self.caps.timed_start   # (by the computer's clock: see below)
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
        self._gain_seen.clear()
        self._lock_fresh = True
        for ch in self._rx_channels:   # what the stream starts at: a block from before a later change keeps saying so
            d = self._direction("rx", ch)
            self._rxstate.starts_at("freq", ch, self._tuning.get(("freq", d, ch), self._now_freq))
            self._rxstate.starts_at("rate", ch, self._tuning.get(("rate", d, ch), self._now_rate))
        self._usb_check(self.get_rx_sample_rate(self._rx_channels[0]), len(self._rx_channels))
        for tracker in self._trackers.values():   # (a new stream: searched again at its first read)
            tracker.started, tracker.due = False, None
        self._rx_at = None if soft else at
        try:
            if soft:
                self._start_by_host("rx", at)
            else:
                self._start_rx()
        finally:
            self._rx_at = None
        self._state["rx"] = True
        self._skip_settling_at_start()
    def _skip_settling_at_start(self):
        """A retune made just before the stream started is still settling (`caps.retune_settle`): skip what remains of it, as
        for a retune made while receiving, so the first block is all at the new frequency"""
        tuned, self._tuned_at = self._tuned_at, None
        if tuned is None or not self.caps.retune_settle or not self._now_rate:
            return
        left = self.caps.retune_settle - (time.monotonic() - tuned)
        if left > 0:
            self._rxstate.discard_before(int(left * self._now_rate))
    def set_rx_channels(self, channels):
        """The channels the receive stream carries, changed while receiving: the stream is stopped and started again with
        `channels` (one or several), and put back as it was if that fails. Not receiving: what the next `start_rx` carries.
        A radio's stream can't change its channels without a gap, in the channels that stay as well: `RxMeta.index`
        jumps, and the tracked gains are searched again, as at any start. Returns the channels"""
        self._ensure_open("set_rx_channels")
        chs = self._channel_list("rx", channels)
        if chs == self._rx_channels:
            return chs
        if not self._state["rx"]:
            self._set_rx_channels(self._hardware_rx_channels(chs))
            self._rx_channels = chs
            return chs
        old = self._rx_channels
        self.stop_rx()
        try:
            self.start_rx(channels=chs)
        except BaseException:
            try:
                self.start_rx(channels=old)
            except Exception:
                self.log.exception("set_rx_channels: the stream of %s could not be started again", list(old))
            raise
        return chs
    def start_rx_at(self, at, channels=None, ports=None):
        """`start_rx(channels, ports, at=at)`: start receiving at a time (the radio's clock where it has one, else the
        computer's: see `start_rx`)"""
        return self.start_rx(channels, ports, at=at)
    @property
    def eof(self):
        """The receive stream has ended for good: a recording that ran out, a server that closed a stream. False for a
        radio, and for what can still come (a recording that loops). `read` then times out"""
        return False
    @property
    def port(self):
        """The network port a stream device listens on (`tcpiq`, `udpiq`: the one bound, when opened with 0); None for
        any other"""
        return None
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
            self._misuse("Device isn't receiving!", err.NotStreaming)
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

    def start_tx(self, channels=None, ports=None, at=None):
        """Start transmitting (then `write`). channels: which to transmit together (default: the last ones, at first 0).
        ports: or the named connectors to transmit on, as `start_rx` takes. at: the device time (`get_time`) the first
        sample written leaves the radio at, where it can (`caps.timed_tx`, a USRP): receiving started at the same time
        (`start_rx(at=)`) lines both up on the radio's clock. Write the samples (a burst of them, which `stop_tx(drain=True)`
        sends whole) before `at`, or what is late goes out late; an `at` already past raises `err.InvalidValue`. Any
        other radio starts by the computer's clock (`time.time()`, seconds since 1970): the call returns at once with the
        stream running, and the first sample written leaves at `at` (the queue is held back until then, less what the
        vendor library and USB hold, `tx_pipeline`), within the accuracy of the computer's clock and that estimate. `start_tx_at(at)` is `start_tx(at=at)`"""
        if self._state["tx"]:
            self._refuse_other_ports("tx", ports, channels)
            self._misuse("Device is already transmitting!", err.Busy)
            return
        self.log.trace("start_tx(%s, at=%s)", channels, at)
        self._ensure_open("start_tx")
        if not self.caps.channels.get("tx"):
            raise err.NotSupported(f"{type(self).NAME} can't transmit")
        soft = at is not None and (self._tx_by_host or not self.caps.timed_tx)
        if at is not None:
            at = self._check_start_time(at, "start_tx", not soft)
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
        self._calibrate_for_quality()
        self._txstate.restart()
        self._tx_underruns = 0
        self._tx_at = None if soft else at
        self._tx_held_until = None
        try:
            if soft:
                self._start_by_host("tx", at)
            else:
                self._start_tx()
        finally:
            self._tx_at = None
        self._state["tx"] = True
    def start_tx_at(self, at, channels=None, ports=None):
        """`start_tx(channels, ports, at=at)`: start transmitting at a time (the radio's clock where it has one, else the
        computer's: see `start_tx`)"""
        return self.start_tx(channels, ports, at=at)
    def stop_tx(self, drain=False):
        """Stop transmitting, at once: what `write` queued and the radio hasn't sent yet is dropped (up to a quarter of a
        second of it, more over a server), as `close` drops it. drain: first wait until all of it has been transmitted, so
        that a burst goes out whole (`err.StreamStalled` if the radio stops taking it; it is stopped either way)"""
        if not self._state["tx"]:
            self._misuse("Device isn't transmitting!", err.NotStreaming)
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
