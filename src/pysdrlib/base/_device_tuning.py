"""`Device`'s tuning: frequency, sample rate, the offsets, and what a stream is told of them"""
import dataclasses
import datetime as _dt
import math

from .. import err
from . import caps as _caps
from . import settings as base_settings
from . import station
from .stream import RxContext, StreamChanges


class _Tuning:
    # ------------------------------------------------------------------ tuning
    def set_rx_sample_rate(self, rate=None, channel=0, flush=False, exact=False):
        """Set the receive sample rate (the nominal one: a frequency correction is applied to what the hardware is asked
        for). What else changes with it: `caps.shared["rate"]` (a device with one clock for both directions sets both).
        flush: while receiving, discard the samples from before the change. A rate beyond what the radio makes is held to
        it with a warning (`strict`: raises). Returns the rate in effect.
        exact: a rate the radio can only come near (it makes the nearest it has) raises `err.InvalidValue` instead, and the rate
        stays what it was; a number is the most it may differ by, in Hz (True: a millionth of the rate)"""
        before = self._tuning.get(("rate", self._direction("rx", channel), channel), self._now_rate) if exact else None
        made = self._tune_rate(rate, "rx", channel, flush)
        if exact and rate is not None:
            self._check_exact(rate, made, exact, before, channel)
        return made
    def _check_exact(self, rate, made, exact, before, channel):
        """Refuse (and put the receive rate back) when `made` is not the `rate` asked for, within `exact`"""
        slack = 1e-6 * abs(rate) if exact is True else float(exact)
        if abs(made - rate) <= slack:
            return
        if before:
            self._tune_rate(before, "rx", channel, False)
        raise err.InvalidValue(f"{type(self).NAME} can't make a sample rate of {rate:,.0f} Hz: the nearest it has is {made:,.0f} Hz")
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
    def tune_rx(self, freq, channel=0, flush=True):
        """Centre the receive stream at `freq` [Hz, over the air] the cheapest way there is: with the software DDC
        (`set_rx_offset`) where the band the radio captures reaches it, which doesn't retune the radio, so there is no wait for
        its synthesizer and no gap in the samples, else with `set_rx_freq`. The antenna port stays the best one at `freq`
        while it is left to the frequency (`is_rx_antenna_auto`), which only a retune does by itself. Not through the DDC
        while `set_rx_lo_offset` keeps the LO off the centre (a pan would undo it). Returns the centre, as `get_rx_freq` says.
        One call on a server, so what it does is not interleaved with another client's"""
        self._ensure_open("tune_rx")
        self._check_channel("rx", channel)
        freq = float(freq)
        if not math.isfinite(freq):
            raise err.InvalidValue(f"the frequency is a number of Hz, not {freq:g}")
        limit = self._rx_offset_limit()
        if limit is not None and not self.get_rx_lo_offset(channel):
            offset = self._rx_offset + freq - self.get_rx_freq(channel)
            if abs(offset) <= limit + 1e-6:
                if self.is_rx_antenna_auto(channel) and self._ports_to_pick("rx", channel):
                    before = self._chain("rx", channel)
                    self._auto_port("rx", channel, freq)
                    if self._chain("rx", channel) is not before:   # (another chain moves frequencies differently: a retune says where)
                        return self.set_rx_freq(freq, channel, flush)
                self.set_rx_offset(offset, channel, flush)
                return float(self.get_rx_freq(channel))
        return self.set_rx_freq(freq, channel, flush)
    def set_tx_freq(self, freq=None, channel=0, after_queued=False):
        """Set the transmit center frequency (see `set_rx_freq`). Raises `err.NotSupported` on a receiver. A change takes
        effect at once, ahead of samples already written (a quarter of a second or more); after_queued=True first waits
        until they have gone out, as `stop_tx(drain=True)` does, so the change lands between them and the next write"""
        self._after_queued(after_queued, "set_tx_freq")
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

    def set_level_calibration(self, offset_db, accuracy=None, span=None, channel=0, *, date=None, temperature=None):
        """What a level in these samples is at the antenna port: dBm = dBFS + `offset_db`, where dBFS has full scale at
        |x| = 1 in the complex64 samples `read` returns. Measured at, and holding for, the receive gains (and gain mode)
        and frequency current now: `get_rx_context` carries it (`level_offset`, `level_accuracy`) while the gains are
        unchanged and the frequency is within `span`, and says None otherwise. accuracy: a standard error [dB] (None:
        not known). span: the width [Hz] centred on the frequency now that it holds over (None: the sample rate now, the
        band it was measured in). date: when it was measured, ISO 8601 text or a datetime (default: now, UTC). temperature: the
        radio's chip then [deg C] (default: `sensors()["temperature"]` now, where the radio reports it, else None): a level
        measured warm is worth less at another temperature. offset_db None: forget it. Returns `get_level_calibration`"""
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
        if date is None:
            date = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        else:
            date = station.when(date)
        if temperature is None:
            temperature = self.sensors(channel).get("temperature") if "temperature" in self.caps.sensors else None
        elif not isinstance(temperature, (int, float)) or isinstance(temperature, bool) or not math.isfinite(temperature):
            raise ValueError(f"temperature is a number [deg C], not {temperature!r}")
        self._level_cal[channel] = {"offset_db": float(offset_db), "accuracy": None if accuracy is None else float(accuracy),
                                    "freq": float(self.get_rx_freq(channel)), "span": float(span),
                                    "gains": self._level_gains(channel), "date": date,
                                    "temperature": None if temperature is None else float(temperature)}
        return self.get_level_calibration(channel)
    def get_level_calibration(self, channel=0):
        """The level calibration given to `set_level_calibration` (None: none): {"offset_db", "accuracy", "freq", "span",
        "gains", "gain_mode", "date", "temperature", "holds"}, where freq, span, gains, gain_mode, date and temperature are what it
        was made at (date and temperature None where not known), and holds says whether the gains and frequency now are still
        those. `sensors()["temperature"]` is the radio's now, to compare with the one then"""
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
                "gains": dict(stages), "gain_mode": "manual", "date": best.date, "temperature": best.temperature, "holds": True}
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
        self._lo_offset = 0.0   # (the offset is this one now, not `set_rx_lo_offset`'s)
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

    def set_rx_lo_offset(self, hz, channel=0, flush=False):
        """Keep the radio's LO `hz` below the frequency you receive (above, if negative), and bring the stream back with
        the software DDC: what leaks from the LO, and the converter's DC offset, land `hz` away from the centre instead of
        on it, and outside the band when `hz` is more than half the sample rate:

            sdr.initialize(freq=100e6, rate=2.4e6)
            sdr.set_rx_lo_offset(1.5e6)        # the radio tunes 98.5 MHz and runs faster; you receive 100 MHz at 2.4 MS/s

        The frequency and rate you receive don't change, and it holds across `set_rx_freq` and `set_rx_sample_rate`.
        The hardware runs fast enough to have room: at least 2.5 times (`hz` and half the rate), a multiple of the
        stream's rate where it can, and a transmitter on the same clock runs at that rate too. That can be several times
        the rate you receive (60 MS/s for 20 MS/s and 11 MHz): a link or host that can't keep up with it loses samples,
        which `RxMeta.gaps` shows. `err.InvalidValue`, with nothing changed, where no rate the radio sustains has room; a
        later rate change that leaves none brings the LO as near as it can, with a warning. 0 puts the LO back on the
        centre. "auto": 0.6 of the sample rate (`settings.lo.AUTO_FRACTION`), outside the band, for the rate now.
        `set_rx_offset` replaces it. The same for every
        channel. `err.NotSupported`: no software DDC (`ddc`, the RX-888's own). Returns the offset in effect"""
        self._ensure_open("set_rx_lo_offset")
        self._check_channel("rx", channel)
        rate = self.get_rx_sample_rate(channel) or self.caps.default_rate
        if isinstance(hz, str):
            if hz != "auto":
                raise err.InvalidValue(f"the LO offset is a frequency in Hz, or \"auto\", not {hz!r}")
            hz = base_settings.lo.AUTO_FRACTION * rate   # (just outside the band: its leakage and DC are not in what is received)
        hz = float(hz)
        if not math.isfinite(hz):
            raise err.InvalidValue(f"the LO offset is a frequency in Hz, not {hz:g}")
        source = self._rx_lo_source(rate, abs(hz))
        if hz:
            if source is None:
                raise err.InvalidValue(f"no rate of {type(self).NAME}'s has room for the LO {hz:,.0f} Hz from a stream of "
                                       f"{rate:,.0f} S/s: use a lower sample rate or a smaller offset")
            self._check_lo_reach(hz)
        self._lo_offset = hz
        if not hz:
            self._place_lo(flush)   # (the radio back first, while the DDC still has its band)
        self._tune_rate(rate, "rx", channel, flush)
        self._control_changed("lo_offset", self.get_rx_lo_offset(channel), channel)
        return self.get_rx_lo_offset(channel)
    def get_rx_lo_offset(self, channel=0):
        """How far below the frequency you receive the LO is kept [Hz]: `set_rx_lo_offset`'s (0: not offset)"""
        self._check_channel("rx", channel)
        return self._rx_offset if self._lo_offset else 0.0

    def _stream_centres(self):
        """The frequency each oscillator's stream is centred at, as (channel, Hz): every one is read before any is set (a
        channel never tuned reads as channel 0's)"""
        freqs = [self._tuning.get(("freq", self._direction("rx", ch), ch), self._now_freq)
                 for ch in range(self.caps.channels.get("rx") or 1)]
        alone = self.caps.shared.get("freq", "channel") == "channel"
        return list(enumerate(freqs if alone else freqs[:1]))

    def _check_lo_reach(self, hz):
        """Raise where the radio can't tune `hz` below a frequency it is receiving"""
        for ch, freq in self._stream_centres():
            if freq is None:
                continue
            chain = self._chain("rx", ch)
            radio = freq if chain is None else chain.to_if(freq)
            radio -= -hz if self.get_rx_inverted(ch) else hz
            if not _caps.contains(self.caps.freq, radio):
                raise err.InvalidValue(f"the radio can't tune {radio:,.0f} Hz, {hz:,.0f} Hz from {freq:,.0f}")

    def _place_lo(self, flush=False):
        """Put the LO where `set_rx_lo_offset` has it, as far as the DDC now allows: the stream stays, the radio moves"""
        limit = self._rx_offset_limit() or 0.0
        hz = math.copysign(min(abs(self._lo_offset), limit), self._lo_offset)
        if abs(self._lo_offset) > limit + 1e-6:
            self._invalid(f"{type(self).NAME}: this sample rate leaves room for the LO {limit:,.0f} Hz from the centre, "
                          f"not {abs(self._lo_offset):,.0f}: using {hz:,.0f}")
        if hz == self._rx_offset:
            return
        centres = self._stream_centres()
        self._rx_offset = hz
        self._set_rx_shift(self._rx_shift())
        for ch, freq in centres:
            if freq is not None:
                self._tune_freq(freq, "rx", ch, flush)

    def _rx_lo_source(self, rate, offset):
        """The hardware rate with room for the LO `offset` Hz from a stream at `rate` (None: none).
        `err.NotSupported`: no DDC to offset with"""
        raise err.NotSupported(f"{type(self).NAME} has no software DDC to offset the LO with (see `ddc`)")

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
        return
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
        return StreamChanges(events, stamps, self._rxstate.discard, self._settle_samples(), self._rx_overload_counts())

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
        if receive and self._lo_offset:
            self._place_lo(flush)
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
        self._control_changed("ppm", self._ppm, channel)
        return self._ppm
    def get_freq_correction(self, channel=0):
        """Frequency reference error [ppm] last set with `set_freq_correction`"""
        return self._ppm
    def get_freq_correction_accuracy(self, channel=0):
        """How well the reference's error is known [ppm, a standard error], as given to `set_freq_correction` (None: not known)"""
        return self._ppm_accuracy
