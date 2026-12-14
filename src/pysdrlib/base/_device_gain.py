"""`Device`'s gain: the one value, its stages, and the modes"""
import time
from .. import err
from .. import units
from . import gainsearch as _capture
from . import gain as _gain
from . import track as _track


_CLIPPED = ("clipping", "the converter overloaded")   # the reasons that hold the gain below the one that clipped


class _Gain:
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
        - "auto": the least gain that gives about the best SNR for what is there now, without clipping it
          (`find_gain(goal="snr")`; not for one stage)
        - "auto-clip": the highest gain that doesn't clip it (`find_gain`): quicker, and often not the best reception
        - "agc", "track", "track-clip": a gain kept, `set_rx_gain_mode` (not for one stage)
        - None: the defaults
        flush: while receiving, discard what was received before the change and its settling time (see `set_rx_freq`).
        Returns the gain in effect, as it was asked for: a `units.dB` for a `units.dB`, else the fraction"""
        if isinstance(gain, str) and gain in _capture.AUTO:
            if stage is not None:
                raise err.InvalidValue(f'set_rx_gain: "{gain}" sets the total gain, not one stage\'s')
            return self.find_gain(channel=channel, goal=_capture.AUTO[gain])
        if isinstance(gain, str) and gain in units.GAIN_MODES:
            if stage is not None:
                raise err.InvalidValue(f'set_rx_gain: "{gain}" is the gain mode, not one stage\'s')
            return self.set_rx_gain_mode(gain, channel=channel)
        return self._set_gain(gain, "rx", stage, channel, flush)
    def set_tx_gain(self, gain=None, stage=None, channel=0, after_queued=False):
        """The transmit gain: a fraction of the device's range, `units.dB(30)` or None (see `set_rx_gain`; there is no
        "auto"). Returns the gain in effect: a `units.dB` for a `units.dB`, else the fraction. after_queued: wait until
        the samples already written have gone out first (`set_tx_freq`)"""
        self._after_queued(after_queued, "set_tx_gain")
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
    def set_tx_gain_db(self, gain, stage, channel=0, after_queued=False):
        """One transmit stage's gain in decibels (see `set_rx_gain_db`). Returns the gain in effect. after_queued: wait
        until the samples already written have gone out first (`set_tx_freq`)"""
        if stage is None:
            raise err.InvalidValue("set_tx_gain_db sets one stage: for the total use set_tx_gain(units.dB(...))")
        self._after_queued(after_queued, "set_tx_gain_db")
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
        was = self._get_gain_db(d, None, channel) if d == "rx" and flush else None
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
            total = self._get_gain_db(d, None, channel)
            self._note("gain", total, channel, flush, at=at)   # (a stage's change is the total's)
            if flush and self._state["rx"] and channel in self._rx_channels and total != was:   # (the flush skipped past that event: say where the stream is at the new gain, as a search does)
                self._rxstate.record(self._rxstate.discard + 1, "gain", total, channel)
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
        """["manual"] and, when the receiver can set its own gain, "agc"; and pysdrlib's "track" and "track-clip\""""
        return list(self.caps.gain_modes[self._direction("rx", channel)])
    def tx_gain_modes(self, channel=0):
        """The transmitter's gain modes (["manual"])"""
        return list(self.caps.gain_modes[self._direction("tx", channel)])
    def set_rx_gain_mode(self, mode, channel=0, seconds=None, headroom_db=None, inline=True):
        """"agc": the radio sets its own gain as it receives, "manual": the gain last set (`set_rx_gain("auto")` is another
        thing: pysdrlib measures and sets a gain once, on any radio). "track" and "track-clip" (every
        receiver with gain stages): `find_gain` (goal "snr" or "clip", as `set_rx_gain`'s "auto" and "auto-clip") searched again between reads when receiving
        starts, the channel is retuned, a read clips, or the noise floor moves and stays moved (`pysdrlib.base.track`).
        For those two, as `find_gain`'s: seconds, how long each of a search's looks is (default: 65536 samples; give it a
        burst's period for a bursty signal), and headroom_db, how far below the gain found to stay (None: 6 dB
        where the signal comes and goes).
        inline: False, and `read` only notes that a search is due (`track_due()`) and leaves it to `track_gain()`: a search is
        a few dozen reads of its own (0.4 s at the first block, on a fast radio), which a program that holds a lock around
        its reads, or keeps a display moving, wants to run where it can wait. The gain stays as it was until it runs
        Raises `err.NotSupported` for a mode the device lacks, `err.InvalidValue` for these with another mode"""
        search = _track.check_search(mode, seconds, headroom_db, inline)
        self._set_gain_mode_of("rx", mode, channel)
        if mode in _track.MODES and search[1] is not None:
            self._headroom[channel] = search[1]
        if mode in _track.MODES:
            self._trackers[channel] = _track.Tracker(_track.MODES[mode], *search, inline=inline)
        return mode
    def set_rx_gain_headroom(self, headroom_db, channel=0):
        """How far below the gain found a tracking mode stays (`set_rx_gain_mode(headroom_db=)`), now and the next time a
        tracking mode is set with `get_rx_gain_headroom`; None: the default (6 dB where the signal comes and goes). Returns it"""
        self._direction("rx", channel)
        if headroom_db is not None:
            _track.check_search("track", None, headroom_db)
            headroom_db = float(headroom_db)
        if headroom_db is None:
            self._headroom.pop(channel, None)
        else:
            self._headroom[channel] = headroom_db
        tracker = self._trackers.get(channel)
        if tracker is not None:
            tracker.headroom_db = headroom_db
        self._control_changed("headroom_db", headroom_db, channel)
        return headroom_db
    def get_rx_gain_headroom(self, channel=0):
        """The headroom last given a tracking mode or `set_rx_gain_headroom` (None: the default), whatever the gain mode is
        now: a program that sets the mode again gives it back"""
        self._direction("rx", channel)
        return self._headroom.get(channel)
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
        if d == "rx" and mode not in _track.MODES:
            self._trackers.pop(channel, None)
        self._gain_mode[(d, channel)] = mode
        if d == "rx":
            self._control_changed("gain_mode", mode, channel)
        return mode

    def _hold_below(self, channel, ceiling):
        """The tracked channel's gain, brought down to `ceiling` dB (None: any) where a search went over it"""
        if ceiling is None or self.get_rx_gain_db(channel=channel) <= ceiling + 1e-9:
            return
        steps = _gain.settings_of(self.rx_gain_stages(channel))
        self.set_rx_gain(units.dB(max([g for g in steps if g <= ceiling] or steps[:1])), channel=channel, flush=True)

    def track_due(self):
        """{channel: why} of the tracked channels a search is due on (`set_rx_gain_mode(inline=False)`: `track_gain` runs it)"""
        return {ch: t.due for ch, t in self._trackers.items() if t.due}

    def track_gain(self, channel=None):
        """Run the searches that `track_due` says are due (those of `channel` only, if given), between reads: from the thread that
        reads, as a search reads the stream itself, and where a wait is harmless. -> {channel: why} of those it ran
        (empty: none was due)"""
        due = {ch: why for ch, why in self.track_due().items() if channel is None or ch == channel}
        if due and not self._tracking:
            self._track_search(due)
        return due

    def _track_read(self, channels, samples, metas):
        """After a read: the tracked channels' gains searched again where it showed a reason to (`base.track`)"""
        if self._tracking:
            return
        now = time.monotonic()
        inline = {}
        for i, ch in enumerate(channels):
            tracker = self._trackers.get(ch)
            if tracker is not None:
                # (a flushed change leaves no event: what the block was received at says it too)
                tuned, was = (metas[i].freq, metas[i].rate), tracker.tuned
                tracker.tuned = tuned
                retuned = any(e.kind in ("freq", "rate") for e in metas[i].events) or was not in (None, tuned)
                why = tracker.observe(now, samples[i], retuned, metas[i].overload)
                if why:   # (a reason to hold the gain down is not lost to one that is only "started")
                    if tracker.due is None or why in _CLIPPED or tracker.due == "started":
                        tracker.due = why
                if tracker.due and tracker.inline:
                    inline[ch] = tracker.due
        if inline:
            self._track_search(inline)

    def _track_search(self, due):
        """Search again the tracked channels in `due` ({channel: why})"""
        self._tracking = True
        try:
            asked = {ch: (t.goal, t.seconds, t.headroom_db) for ch, t in ((ch, self._trackers[ch]) for ch in due)}
            for goal, seconds, headroom_db in sorted(set(asked.values()), key=str):
                chs = [ch for ch in due if asked[ch] == (goal, seconds, headroom_db)]
                before = {ch: self.get_rx_gain_db(channel=ch) for ch in chs}
                for ch in chs:
                    if due[ch] in _CLIPPED:
                        self._trackers[ch].clipped(before[ch])
                try:
                    search = {} if headroom_db is None else {"headroom_db": headroom_db}
                    if seconds:
                        search["count"] = _track.samples(seconds, self.get_rx_sample_rate(chs[0]))
                    self.find_gain(channel=chs if len(chs) > 1 else chs[0], goal=goal, near=before, **search)
                    for ch in chs:
                        self._hold_below(ch, self._trackers[ch].ceiling)
                except Exception as exc:   # (a search that failed is tried again after the hold, not every read)
                    self.log.warning("gain tracking: the search on channel %s failed: %s", chs, exc)
                for ch in chs:
                    self.log.info("gain tracking: channel %s %s: %g -> %g dB", ch, due[ch], before[ch],
                                  self.get_rx_gain_db(channel=ch))
                    self._trackers[ch].searched(time.monotonic())
        finally:
            self._tracking = False
