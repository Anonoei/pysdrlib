"""`Device`'s helpers, and the hooks a driver defines"""
import math
import time
import numpy as np
from .. import warn
from .. import err
from . import caps as _caps
from . import gain as _gain
from . import settings


class _Hooks:
    # --- Helpers/Utils --- #
    def _invalid(self, msg):
        """An out-of-range value: a warning (it is clamped), or with `strict` an error"""
        if self.strict:
            raise err.InvalidValue(msg.split(": using ")[0])   # (nothing is used: it isn't clamped)
        warn.InvalidValue(msg)

    def _misuse(self, msg, exc):
        """A call that changes nothing (starting what is started, stopping what is stopped): logged, or with `strict` an
        error (`exc`) too, as a program that means to count on it wants"""
        if self.strict:
            raise exc(msg)
        self.log.warning(msg)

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
            self._note("gain", self._get_gain_db("rx", None, channel), channel, False, at=at)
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
        return
    def _rx_ddc_for(self, rate):
        """The hardware rate a DDC makes receive rate `rate` from, or None (the hardware makes it, or nothing can)"""
        return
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
        return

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
    def _standard_sensors(self, raw, channel):
        """The facts `sensors` gives under the same names on every radio, from `raw` (what `_sensors` gave) and the radio:
        {"ref_locked": bool, "lo_locked": bool, "temperature": deg C, "clock_source": str}, whichever it knows. Declare them in
        `caps.sensors`"""
        return {}
    def _calibrate_tx(self, channel):
        """Calibrate the transmitter at the frequency it is tuned to now (`calibrate_tx`; declare `caps.tx_calibration`). A radio
        that calibrates it of its own accord at stream starts or tunes, as most do, is made to do so only here: a calibration puts
        a carrier pulse on the air"""
        raise err.NotSupported(f"{type(self).NAME} has no transmitter calibration to run")
    def _get_clock_source(self):
        """The reference in use, as the hardware says (default: the one last selected)"""
        return self._clock_source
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
    def _tx_held_left(self):
        """Seconds a host-timed start still holds the transmit queue back (nothing goes out, so a queue that takes nothing is
        not stalled): 0 when it is let go, or there was none"""
        until = self._tx_held_until
        return 0.0 if until is None else max(0.0, until - time.time())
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
            held = self._tx_held_left()
            if held:   # (the start is holding the queue: the wait for a stall begins when it is let go)
                left, moved = pending, now + held
            elif pending != left:
                left, moved = pending, now
            elif now - moved > stall + min(pending, settings.tx.BLOCK) / rate:
                raise err.StreamStalled(f"{type(self).NAME} stopped transmitting with {pending} samples still to send")
            time.sleep(0.005)
            stats = [self._tx_stats(slot=k) for k in range(len(self._tx_channels))]
        written = max(s.get("written", 0) for s in stats)
        if written:
            time.sleep(self._tx_unsent(written) / rate + self.TX_TAIL_SECONDS)
    def _check_start_time(self, at, name, hardware):
        """`at` as a float, refused unless it is in the future: of the radio's clock (`hardware`) or the computer's"""
        at = float(at)
        self._finite(at, f"{name}: at")
        now = self.get_time() if hardware else time.time()
        if not at > now:
            late = err.Late(f"{name}: at={at:.3f} is not after the {'device' if hardware else 'computer'}'s time now, {now:.3f}")
            late.at, late.now = at, now
            raise late
        return at
    def _start_by_host(self, direction, at):
        """Start a stream by the computer's clock, for a radio with none of its own: wait for `at`, then start (a driver
        that can do better, `NativeDevice`, starts early by what the radio takes to deliver, in the extension)"""
        self._wait_until(at)
        (self._start_rx if direction == "rx" else self._start_tx)()
    def _wait_until(self, at):
        """Sleep until the computer's clock reaches `at` (a start by it: a few milliseconds, not to the sample)"""
        while True:
            left = at - time.time()
            if left <= 0:
                return
            time.sleep(min(left, 0.05) if left > 0.003 else 0.0002)
    def _after_queued(self, wait, name):
        """With `wait` (`set_tx_freq(after_queued=True)`...), while transmitting: until what was written has gone out"""
        if wait:
            self._ensure_open(name)
            if self.state["tx"]:
                self._tx_drain()
    def _tx_unsent(self, written):
        """The most samples that may still be on their way to the air once the queues are empty, of `written`"""
        return min(self.TX_IN_FLIGHT, written)
    def _tx_stats(self, slot=0):
        raise err.NotSupported(f"{type(self).NAME} has no transmit statistics")
