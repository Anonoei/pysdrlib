"""`Device`'s filter, antenna, clock, sensors and device-specific settings"""
import contextlib
import time

from .. import err
from . import loopback as _loopback
from . import settings


class _Controls:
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
    def rx_antenna_info(self, channel=0, auto=False):
        """Each receive antenna port and what is on it, as `rx_antennas` lists them (one entry, port None, when there is
        just the one): [{"port", "label", "chain", "antenna", "inverted", "selected"}]. label: the port as a line of text
        (`RX2: ANT500 (Whip / monopole, ...)`, as `describe_rx_antennas` has it, without "in use"); chain: the name of the
        `caps.Chain` the port goes through (None: none declared); antenna: `Chain.describe()` of the antenna fitted (None:
        not known; `pysdrlib.base.antennas.format_antenna` makes text of it); inverted: whether the spectrum comes mirrored
        there (see `get_rx_inverted`); selected: whether it is the port in use (None for each of several when none was ever
        selected: the radio's default). auto=True: a first row, port "auto" (label "auto"), is what a list to choose from
        shows: selected when the frequency picks the port (`is_rx_antenna_auto`), and then no port is (a radio with just the
        one port has no such row)"""
        return self._antenna_info("rx", channel, auto)
    def describe_rx_antennas(self, channel=0):
        """`rx_antenna_info` as lines of text, one a port that has something to say: `RX2: ANT500 (Whip / monopole, ...) (in use)`"""
        from .antennas import describe_port
        lines = (describe_port(a["port"], a["antenna"], selected=bool(a["port"]) and bool(a["selected"]), inverted=a["inverted"])
                 for a in self.rx_antenna_info(channel))
        return [line for line in lines if line]
    def tx_antenna_info(self, channel=0, auto=False):
        """Each transmit antenna port and what is on it: as `rx_antenna_info`"""
        return self._antenna_info("tx", channel, auto)

    def _antenna_info(self, d, channel, auto=False):
        self._direction(d, channel)
        ports = list(self.caps.antennas[d]) or [None]
        chosen = self._antenna.get((d, channel))
        by_frequency = auto and len(ports) > 1 and (d, channel) not in self._antenna_chosen
        out = []
        if auto and len(ports) > 1:
            out.append({"port": "auto", "label": "auto", "chain": None, "antenna": None, "inverted": False, "selected": by_frequency})
        for port in ports:
            chain = self._chain_for_port(d, port, channel)
            antenna, inverted = (chain.describe() if chain else None), bool(chain and chain.invert)
            out.append({"port": port, "label": _label(port, antenna, inverted),
                        "chain": (chain.name or None) if chain else None, "antenna": antenna, "inverted": inverted,
                        "selected": True if len(ports) == 1 else (False if by_frequency else (None if chosen is None else port == chosen))})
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

    def is_rx_antenna_auto(self, channel=0):
        """Whether the frequency picks the receive antenna port (the default: `set_rx_antenna("auto")` or none chosen), as
        against a port named with `set_rx_antenna`. `get_rx_antenna` says the port in use either way"""
        self._direction("rx", channel)
        return ("rx", channel) not in self._antenna_chosen
    def is_tx_antenna_auto(self, channel=0):
        """`is_rx_antenna_auto`, for the transmit antenna"""
        self._direction("tx", channel)
        return ("tx", channel) not in self._antenna_chosen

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
        self._control_changed("clock", name)
        return name
    def get_clock_source(self):
        """The reference clock in use, as the hardware says it where it can (`caps.sensors` has "clock_source"), else the one
        last selected (None: never set)"""
        return self._get_clock_source() if self._state["open"] else self._clock_source

    def set_bias_t(self, bias):
        """Set bias-t"""
        self.log.trace("set_bias_t(%s)", bias)
        self._ensure_open("set_bias_t")
        self._set_bias_t(bias)
        self._settings[("bias_t", 0)] = bool(bias)

    # ------------------------------------------------------------------ sensors and the device's clock
    def sensors(self, channel=0):
        """{name: value} of what the radio measures of itself and a channel ({}: nothing). Names are the radio's own,
        after "mboard.", "rx." or "tx.": mboard.ref_locked, rx.lo_locked, rx.rssi. And, where the hardware reports them, the same
        three facts under the same names on every radio (`caps.sensors` lists the ones this radio gives):

        - ref_locked (bool): the reference clock is locked (to the external one, or the GPS's, when it is used)
        - lo_locked (bool): the synthesizers in use are locked: the receiver's, and the transmitter's while transmitting
        - temperature (float, deg C): the radio's chip
        - clock_source (str): the reference in use, as the hardware says it (`get_clock_source`)"""
        self._ensure_open("sensors")
        self._check_channel("rx", channel)
        raw = self._sensors(channel)
        return {**raw, **self._standard_sensors(raw, channel)}
    def get_time(self):
        """The device's time [s]. Raises `err.NotSupported` for a radio without a clock (`caps.hardware_time`)"""
        self._need_clock("get_time")
        return self._get_time()
    def now(self):
        """The time `start_tx(at=)` and `start_rx(at=)` take, now: the radio's clock (`get_time`) where it times transmits, else the
        computer's (`time.time()`). `now() + 2` is two seconds from now, on any radio (`get_time` raises for one with no clock).
        Over a server it is the server's"""
        self._ensure_open("now")
        if self.caps.timed_tx and not self._tx_by_host:
            return self.get_time()
        return time.time()
    def sample_time(self, meta, offset=0):
        """When sample `offset` of the block `meta` describes was received, as a time `start_tx(at=)` takes: the radio's
        clock (`RxMeta.hw_time`) where it times transmits, else the computer's (`time.time()`, seconds since 1970), which
        `RxMeta.time` (`time.monotonic()`) is not. `sample_time(meta) + delay` is when to start a reply `delay` later.
        Raises `err.NotSupported` for a block with no time"""
        from .stream import RxMeta, _elapsed
        if not isinstance(meta, RxMeta):
            raise TypeError(f"sample_time takes the RxMeta of the block, not {type(meta).__name__}")
        later = _elapsed(meta, offset % meta.count if meta.count else 0)
        if self.caps.timed_tx and not self._tx_by_host:
            if meta.hw_time is None:
                raise err.NotSupported(f"{type(self).NAME}: the block has no radio time (hw_time)")
            return meta.hw_time + later
        if meta.time is None:
            raise err.NotSupported("the block has no time")
        return time.time() - time.monotonic() + meta.time + later
    def set_time(self, seconds=0.0, at_pps=False):
        """Set the device's time; at_pps: on the next PPS edge (to align several radios: see the clock and time sources).
        Raises `err.NotSupported` for a radio without a clock"""
        self._need_clock("set_time")
        self._finite(float(seconds), "Time")
        self._set_time(float(seconds), bool(at_pps))
    def calibrate_tx(self, channel=0):
        """Calibrate the transmitter (its I/Q balance and LO leakage) at the frequency it is tuned to now. A radio with
        `caps.tx_calibration` calibrates it only here, never at a stream start, a tune or when it opens: a calibration sends a
        short tone through the transmitter, a carrier pulse on the air (a B2xx: two, 11 ms apart, stronger than a minimum-gain
        transmission), which a radio that did it of its own accord would put on the air with nothing asked for. So the
        transmitter stays as it was reset (a mirror image and a carrier a few tens of dB below the signal) until this: call it
        after `set_tx_freq`, again after a retune of 100 MHz or more, and before a transmission whose spectral purity matters.
        **This transmits** (the calibration tone, at no gain you set). Raises `err.NotSupported` on a radio without it
        (`caps.tx_calibration`), `err.Busy` while transmitting, and `err.InvalidValue` before the transmit frequency is set"""
        self._ensure_open("calibrate_tx")
        self._need_tx("tx")
        self._check_channel("tx", channel)
        if not self.caps.tx_calibration:
            raise err.NotSupported(f"{type(self).NAME} has no transmitter calibration to run (caps.tx_calibration)")
        if self._state["tx"]:
            raise err.Busy("calibrate_tx: stop_tx() first")
        if self.get_tx_freq(channel) is None:
            raise err.InvalidValue("calibrate_tx: set the transmit frequency first (it calibrates where the transmitter is tuned)")
        self.log.info("calibrate_tx(%s)", channel)
        self._calibrate_tx(channel)
        self._tx_calibrated[channel] = self.get_tx_freq(channel)
    def status(self):
        """What the radio is doing and how it is kept, one dict the same on every radio (a key it has no meaning for is
        None). Cheap enough to poll, and never changes the radio:

        - open, rx, tx (bool): the stream states
        - rx_freq, rx_rate (channel 0), tx_freq, tx_rate: where it is tuned (None: not set)
        - clock_source: the reference in use (`get_clock_source`); ref_locked, lo_locked, temperature: the standard sensors
          (`sensors`), None where the radio doesn't report them
        - time: the device's clock (None without one)
        - tx_calibrated: the frequency (Hz) the transmitter was last calibrated at, or None (not by `calibrate_tx`, or not
          calibratable: `caps.tx_calibration`); tx_quality: `get_tx_quality`
        - dc_correction: the software DC removal; settings: the radio's own tracking and similar settings, by name
          (`settings`)"""
        out = {"open": self._state["open"], "rx": self._state["rx"], "tx": self._state["tx"],
               "tx_quality": self.tx_quality, "dc_correction": self.dc_correction,
               "tx_calibrated": self._tx_calibrated.get(self._tx_channels[0]), "clock_source": None,
               "rx_freq": None, "rx_rate": None, "tx_freq": None, "tx_rate": None,
               "ref_locked": None, "lo_locked": None, "temperature": None, "time": None, "settings": {}}
        if not self._state["open"]:
            return out
        out["clock_source"] = self.get_clock_source()
        if self.caps.channels.get("rx"):
            out["rx_freq"], out["rx_rate"] = self.get_rx_freq(), self.get_rx_sample_rate()
        if self.caps.channels.get("tx"):
            out["tx_freq"], out["tx_rate"] = self.get_tx_freq(), self.get_tx_sample_rate()
        if self.caps.hardware_time:
            out["time"] = self.get_time()
        if self.caps.sensors:
            have = self.sensors()
            for key in ("ref_locked", "lo_locked", "temperature"):
                out[key] = have.get(key)
        for name in self.settings():
            out["settings"][name] = self.get_setting(name)
        return out
    def describe_status(self, status=None):
        """`status` (default: `self.status()`) as one line of text: the clock, whether the reference and the LO are locked
        (an internal clock has no reference to lock to), the temperature and where the transmitter was calibrated; what it has no
        meaning for is left out. "" for a radio that is not open"""
        from .. import units
        if status is not None and not isinstance(status, dict):
            raise TypeError(f"describe_status takes what `status()` returns (a dict), not {type(status).__name__}")
        hw = self.status() if status is None else status
        parts = []
        if hw.get("clock_source"):
            parts.append(f"clock {hw['clock_source']}")
        for key, label in (("ref_locked", "reference"), ("lo_locked", "LO")):
            if hw.get(key) is None or (key == "ref_locked" and hw.get("clock_source") == "internal"):
                continue
            parts.append(f"{label} {'locked' if hw[key] else 'NOT LOCKED'}")
        if hw.get("temperature") is not None:
            parts.append(f"{hw['temperature']:.0f} °C")
        if hw.get("tx_calibrated") is not None:
            parts.append(f"transmitter calibrated at {units.format(hw['tx_calibrated'], 'Hz')}")
        return " · ".join(parts)
    def set_tx_quality(self, quality):
        """How the transmitter is kept: "quiet" (the default) puts nothing on the air but what you write: `start_tx` never
        calibrates, so a radio that has a calibration (`caps.tx_calibration`) transmits with its reset I/Q balance (an image
        about 36 dB down, on a B210). "clean" calibrates it at the first `start_tx` at a frequency 100 MHz or more from the
        last calibration (`calibrate_tx`), so every transmission is as pure as the radio makes it, at the price of a carrier
        pulse (a few ms, before the first sample) at that `start_tx`. A radio without a calibration is the same either way"""
        if quality not in ("quiet", "clean"):
            raise err.InvalidValue(f"tx_quality is 'quiet' or 'clean', not {quality!r}")
        self.tx_quality = quality
        return quality
    def get_tx_quality(self):
        """`set_tx_quality`'s setting"""
        return self.tx_quality
    def _calibrate_for_quality(self):
        """At `start_tx`: calibrate the transmitters in use that `tx_quality="clean"` finds out of date"""
        if self.tx_quality != "clean" or not self.caps.tx_calibration:
            return
        for ch in self._tx_channels:
            freq, at = self.get_tx_freq(ch), self._tx_calibrated.get(ch)
            if freq is not None and (at is None or abs(freq - at) >= settings.tx.CAL_SPAN):
                self.calibrate_tx(ch)
    def measure_tx_rx_latency(self, burst_seconds=0.002, repeat=3, timeout=10.0):
        """Measure the time from a sample leaving the transmitter (at a time of the radio's clock: `start_tx(at=)`) to the same
        sample in what the receiver reads (`RxMeta.hw_time`'s clock), and keep it in `caps.tx_rx_latency` (seconds, with
        `caps.tx_rx_latency_measured` True). It holds for the sample rate it is measured at, and depends little on anything
        else. A radio that transmits and receives at once and has a clock (`caps.timed_tx`): a USRP.

        The receiver has to hear the transmitter: a cable with an attenuator, or an antenna beside another. **This
        transmits** a random burst of `burst_seconds` (an eight-hundredth of the transmit gain's range is plenty; the gain
        is the one set), `repeat` times, on the tuned frequency: choose a frequency you may use, and a gain you set low
        first. Raises `err.NotSupported` if the burst isn't heard (the message says how loud it stood).

        Returns {"seconds", "samples" (at "rate"), "rate", "spread" (seconds the runs differ by), "runs", "peak_db" (the
        quietest run's correlation peak over its floor), "freq"}"""
        self._ensure_open("measure_tx_rx_latency")
        return _loopback.measure_tx_rx_latency(self, burst_seconds, repeat, timeout)
    @contextlib.contextmanager
    def host_clock_starts(self):
        """While inside, `start_tx(at=)` takes the computer's clock even on a radio with a clock of its own, as a radio with
        none does: how `measure_tx_start_latency` sees what such a start does (a radio with none always starts that way)"""
        before, self._tx_by_host = self._tx_by_host, True
        try:
            yield self
        finally:
            self._tx_by_host = before
    @property
    def tx_start_latency(self):
        """Seconds a transmit start by the computer's clock is made early by (`measure_tx_start_latency`, or a
        `frontends.json` entry's `tx_start_latency`); None on a radio that doesn't start that way here"""
        return None
    @property
    def rx_start_latency(self):
        """Seconds a receive stream takes from `start_rx` to its first sample, as the last start measured it: what a start by
        the computer's clock is made early by (None: not known, or not a start that way)"""
        return None
    def get_start_latency(self) -> dict:
        """{"rx": `rx_start_latency`, "tx": `tx_start_latency`} (what a client asks a server for)"""
        return {"rx": self.rx_start_latency, "tx": self.tx_start_latency}
    def set_start_latency(self, rx=None, tx=None):
        """Tell the radio how long its starts by the computer's clock take (`rx_start_latency`, `tx_start_latency`: seconds,
        as `pysdrlib calibrate latency` measured them), so the first start is as exact as later ones"""
        raise err.NotSupported(f"{type(self).NAME} starts by its own clock or the vendor library: no start latency to give")
    def measure_rx_start_latency(self, repeat=8, timeout=5.0):
        """Start the receive stream `repeat` times and find how long it takes from the call to its first sample, and keep
        the median as `rx_start_latency`. It needs no antenna. Returns {"seconds", "spread" (of the runs), "runs", "rate"}"""
        raise err.NotSupported(f"{type(self).NAME} doesn't time its receive starts")
    def measure_tx_start_latency(self, burst_seconds=0.002, repeat=5, timeout=10.0):
        """Measure how early a transmit start by the computer's clock (what a radio with no clock of its own does for
        `start_tx(at=)`) has to release the queue for its first sample to leave at the time asked, and keep it as
        `tx_start_latency` (a radio that has a clock to see the burst by and starts by the host here: the same call on
        its siblings without one starts the same way). Run once per radio, then put the figure in its `frontends.json` entry
        (`"tx_start_latency"`) so a server applies it at every open. Needs what `measure_tx_rx_latency` does (the receiver
        hears the transmitter), and **transmits** the same way; it measures the transmit-to-receive time first if
        `caps.tx_rx_latency_measured` isn't set.

        Returns {"seconds" (the lead now in effect), "error" (how late the burst was before it), "spread" (of the runs),
        "runs", "clock_error" (the computer's and the radio's clocks, as far as they were compared), "peak_db", "rate", "freq"}"""
        self._ensure_open("measure_tx_start_latency")
        return _loopback.measure_tx_start_latency(self, burst_seconds, repeat, timeout)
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
        self._control_changed(f"set:{name}", value, channel)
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

def _label(port, antenna, inverted):
    """A port as one line of text: `RX2: ANT500 (Whip / monopole, ...) (mirrored)`; the bare name when nothing is known of it"""
    from .antennas import describe_port
    line = describe_port(port, antenna, inverted=inverted)
    return line if antenna or inverted else (port or "")
