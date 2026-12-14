"""`Device`'s capabilities, station information and USB link"""
import dataclasses
from .. import units as _units
from .. import warn
from .. import err
from . import caps as _caps
from . import station as _station
from . import track as _track
from . import usb as _usb
from . import settings


def _tracks(dev):
    return any(m in _units.GainMode.TRACKING for m in dev.rx_gain_modes())


def _pans(dev):
    reach = dev.get_rx_offset_range()
    return reach is not None and reach[1] > 0


# What `Device.can` knows: a name -> whether this radio does it now (what a program asks before it shows or calls something;
# `pysdrlib.has` is whether the library has the call at all)
_CAN = {
    "rx": lambda d: bool(d.caps.channels.get("rx")),
    "tx": lambda d: bool(d.caps.channels.get("tx")),
    "stimulate": lambda d: bool(d.caps.channels.get("tx")),
    "retune": lambda d: not d.caps.fixed,
    "pan": _pans,                                              # `tune_rx` without a retune: the software DDC reaches off the centre
    "lo_offset": lambda d: "ddc" in d.caps.settings,           # `set_rx_lo_offset`: there is a software DDC to bring the stream back
    "tracking": _tracks,
    "agc": lambda d: "agc" in d.rx_gain_modes(),
    "antenna_choice": lambda d: len(d.rx_antennas()) > 1,
    "clock_choice": lambda d: bool(d.caps.clock_sources),
    "hardware_time": lambda d: bool(d.caps.hardware_time),
    "timed_start": lambda d: bool(d.caps.timed_start),
    "timed_tx": lambda d: bool(d.caps.timed_tx),
    "sensors": lambda d: bool(d.caps.sensors),
    "tx_calibration": lambda d: bool(d.caps.tx_calibration),
}


class _Info:
    def can(self, what: str) -> bool:
        """Whether this radio can do `what` (one of `abilities()`'s names), as against whether the library has the call
        (`pysdrlib.has`): "pan" (`tune_rx` without a retune), "lo_offset", "tracking", "timed_tx"... `ValueError` for another name"""
        try:
            ask = _CAN[what]
        except KeyError:
            raise ValueError(f"no ability {what!r}: one of {', '.join(_CAN)}") from None
        self._ensure_open("can")
        return bool(ask(self))

    def abilities(self) -> dict:
        """Every name `can` takes, with its answer for this radio"""
        return {name: self.can(name) for name in _CAN}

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
                                                  getter="_get_ddc", default=True, group="DDC")
                c.settings["ddc_bandwidth"] = _caps.Setting(float, "Share of the DDC's rate out that is passband (0.5 to 0.92)",
                                                            "_set_ddc_bandwidth", getter="_get_ddc_bandwidth",
                                                            default=settings.native.DDC_BANDWIDTH, group="DDC", when=("set:ddc", True))
                c.settings["ddc_rejection"] = _caps.Setting(float, "How far down the DDC's stopband is [dB] (40 to 140)",
                                                            "_set_ddc_rejection", getter="_get_ddc_rejection",
                                                            default=settings.native.DDC_REJECTION, group="DDC", when=("set:ddc", True))
            from .device import Device   # (it is made of this module)
            if type(self)._set_bias_t is not Device._set_bias_t and "bias_t" not in c.settings:
                c.settings["bias_t"] = _caps.Setting(bool, "Power on the antenna port (bias tee)", "set_bias_t", default=False,
                                                   advanced=False)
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

    @property
    def label(self) -> str:
        """What to call this radio to a person: its owner's description (`set_description`) or the driver's name with the
        unit's serial ("Name 2548102"). A radio on a server adds its id there and where ("name-0 (id) on radiohost")"""
        caps = self.caps
        return caps.description or " ".join(filter(None, (type(self).NAME, str(caps.info.get("serial") or ""))))

    def rate_warning(self, rate=None, channels=None):
        """What the radio can't do at `rate` [S/s] (default: the receive rate now) with `channels` streaming (default: those
        the stream carries): "" when nothing, else a sentence for a log or a status line. Past `caps.max_rate` it is expected
        to lose samples: an RTL-SDR over 2.56 MS/s, a B210 with two channels streaming over half its rate"""
        self._ensure_open("rate_warning")
        rate = float(self.get_rx_sample_rate() if rate is None else rate)
        channels = len(self._rx_channels) if channels is None else (channels if isinstance(channels, int) else len(tuple(channels)))
        most = self.caps.max_rate(channels)
        if most is None or rate <= most * (1 + 1e-9):
            return ""
        return (f"{type(self).NAME} at {_units.format(rate, 'S/s')}: over the {_units.format(most, 'S/s')} it can keep up with"
                + (f" streaming {channels} channels" if channels > 1 else "") + ", it is expected to lose samples")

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

    def set_gain_table(self, points):
        """What the gain settings really are, measured beforehand: dicts of freq, span, gain_db (the total the radio reports), error_db
        (what it does beyond that) and optionally accuracy, channel, port, date and temperature (`station.GainPoint`). Between
        the gains measured at a frequency the error is interpolated. `get_rx_gain_actual_db` gives the gain with it. The gain
        set and reported stays as it is. [] or None: none"""
        self._gain_table = [_station.GainPoint.make(p) for p in points or []]

    def get_gain_table(self) -> list:
        """The points `set_gain_table` was given, as dicts"""
        return [{"freq": p.freq, "span": p.span, "gain_db": p.gain, "error_db": p.error_db,
                 **{k: v for k, v in (("accuracy", p.accuracy), ("channel", p.channel), ("port", p.port), ("date", p.date),
                                      ("temperature", p.temperature)) if v is not None}} for p in self._gain_table]

    def get_rx_gain_error_db(self, channel=0, gain=None):
        """The error [dB] of a total gain (default: the one set now) as `set_gain_table` says, at the frequency and antenna now (0.0:
        no point holds)"""
        self._ensure_open("get_rx_gain_error_db")
        self._check_channel("rx", channel)
        g = self.get_rx_gain_db(channel=channel) if gain is None else float(gain)
        if g is None:
            return 0.0
        error = _station.gain_error(self._gain_table, channel, self.get_rx_freq(channel), self.get_rx_antenna(channel), g)
        return 0.0 if error is None else float(error)

    def get_rx_gain_actual_db(self, channel=0):
        """The total receive gain [dB] with its error from `set_gain_table`: what the radio does, where `get_rx_gain_db` says what
        was set (None for a radio with no gain)"""
        g = self.get_rx_gain_db(channel=channel)
        return None if g is None else g + self.get_rx_gain_error_db(channel, g)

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
        if ports is not None and not isinstance(ports, dict):
            raise TypeError(f"set_ports takes {{name: caps.Port}}, not {type(ports).__name__}")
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
