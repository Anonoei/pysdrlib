"""`Sim`'s driver side: the hooks every driver defines, over the simulated radio"""
import math
import threading
import time

import numpy as np

from .. import err
from ..air import Air
from ..base.caps import GainStage
from ..base.lib import samples as _samples
from ._txqueue import TxQueue

TX_GAIN = GainStage(1, 0, 47, 47)   # the "PA" stage of a transmitting sim: 47 dB is full scale, each dB less is 1 dB down


class _Hooks:
    # --- driver-style plumbing --- #
    @staticmethod
    def _part(spec):
        if isinstance(spec, dict):
            part = dict(spec)
        else:
            offset, level = spec
            part = {"offset": offset, "level": level}
        if ("offset" in part) == ("freq" in part):
            raise ValueError(f"a sim signal part needs one of 'offset' or 'freq': {spec!r}")
        part.setdefault("level", -6.0)
        return part

    @staticmethod
    def _air(air):
        return air if isinstance(air, Air) or air is None else Air(str(air))

    @property
    def _synthetic(self):
        return bool(self.tones or self.bursts or self.noise is not None or self.gain_ref is not None
                    or any(self.channel_db) or self.air is not None or self._flawed)

    @property
    def _flawed(self):
        return bool(self.spurs) or any(v is not None for v in (self.adc_noise, self.dc, self.lo_leak, self.oip3, self.p1db))

    @property
    def _clock(self):
        """The air's clock this sim is on: the wall clock when realtime, else its own samples"""
        return "wall" if self.realtime else "samples"

    def _center(self, index):
        """The frequency the signal is at, at sample `index` (a delayed retune switches there)"""
        pending = self._pending_cf
        if pending is not None and index >= pending[0]:
            self._sim_cf, self._pending_cf = pending[1], None
        return self._sim_cf if self._sim_cf is not None else self._rx_freq

    def _offset(self, part, freq):
        return part["offset"] if "offset" in part else part["freq"] - freq

    def _in_band(self, part, freq, fs):
        """Within +-rate/2 of the tuning: beyond, a radio's filters remove it (it would alias in otherwise)"""
        return abs(self._offset(part, freq)) < fs / 2

    @property
    def _gain(self):   # channel 0's stages
        return self._gains[0]

    def _heard_channels(self):
        """The channel whose signal each slot of the stream carries: as the driver was asked"""
        asked = self._asked
        return asked if asked is not None and len(asked) == len(self.rx_channels) else self.rx_channels

    def _received(self, x, ch):
        """Channel `ch`'s samples of the built signal `x` (the block being made, from sample `_produced`): turned by
        ch*90 degrees, scaled by its gain, with the receiver's flaws, clipped as an ADC would"""
        scale = 10 ** (self.channel_db[ch] / 20) * np.exp(0.5j * np.pi * ch)
        gain = 1.0
        if self.gain_ref is not None:
            gain = 10 ** ((sum(self._gains[ch].values()) - self.gain_ref) / 20)
        out = np.empty(len(x), np.complex64)
        _samples.receiver_flaws(
            out, x, np.complex64(scale * gain),
            leak=None if self.lo_leak is None else 10 ** (self.lo_leak / 20) * gain,
            # (the input amplitude giving p1db out is 0.874 A, and out is 1 dB under it)
            a2=0.0 if self.p1db is None else (10 ** ((self.p1db + 1) / 20) / 0.8744) ** 2,
            oip3=0.0 if self.oip3 is None else 10 ** (self.oip3 / 10),
            dc=None if self.dc is None else complex(self.dc))
        for t in self.spurs or ():
            if abs(t["offset"]) < self._rx_rate / 2:
                self._add_tone(out, t["offset"] / self._rx_rate, self._produced, 10 ** (t["level"] / 20))
        if self.adc_noise is not None:
            self._adc_noise.add(out, np.sqrt(10 ** (self.adc_noise / 10) / 2))
        _samples.clip_unit(out)
        return out

    def _synth(self, first, n):
        """`n` samples of the built signal from sample `first`, before gain and the ADC"""
        pending = self._pending_cf
        if pending is not None and first < pending[0] < first + n:   # a retune lands inside: two pieces
            cut = pending[0] - first
            return np.concatenate((self._synth(first, cut), self._synth(first + cut, n - cut)))
        freq, fs = self._center(first), self._rx_rate
        idx = first + np.arange(n, dtype=np.float64)
        out = np.zeros(n, dtype=np.complex64)
        tones = self.tones or ([] if self.bursts or self.noise is not None or self.air is not None else
                               [{"offset": self._tone if self._tone is not None else fs / 8, "level": 20 * np.log10(0.5)}])
        for t in tones:
            if not self._in_band(t, freq, fs):
                continue
            self._add_tone(out, self._offset(t, freq) / fs, first, 10 ** (t["level"] / 20))
        for b in self.bursts:
            if not self._in_band(b, freq, fs):
                continue
            period, duration = max(1, int(b["period"] * fs)), int(b["duration"] * fs)
            on = (idx % period) < duration
            if not on.any():
                continue
            sps = max(1, int(fs / b.get("symbol_rate", fs / 16)))
            sym = (idx // sps).astype(np.int64)
            sym -= sym[0]
            qpsk = np.exp(1j * (np.pi / 4 + np.pi / 2 * self._rng.integers(0, 4, sym[-1] + 1))).astype(np.complex64)[sym]
            carrier = np.zeros(n, np.complex64)
            self._add_tone(carrier, self._offset(b, freq) / fs, first, 1.0)
            out += on * 10 ** (b["level"] / 20) * qpsk * carrier
        if self.noise is not None:
            self._noise.add(out, np.sqrt(10 ** (self.noise / 10) / 2))
        if self.air is not None:
            out += self._air_rx.receive(first, n, freq, fs, self._clock)
        return out

    @staticmethod
    def _add_tone(out, cycles, first, amp):
        """out += amp exp(2j pi cycles k), k from sample `first`: the phase is wrapped to one cycle in float64 (exact for
        any sample index), then evaluated in float32"""
        _samples.tone_add(out, float(first), float(cycles), float(amp))

    def _lose(self, count):
        if count > 0:
            for slot in range(len(self.rx_channels)):
                self.device.skip_rx(int(count), slot)
            self._produced += int(count)

    def _make_block(self):
        n = self._block
        tone = self._tone if self._tone is not None else self._rx_rate / 8
        cycles = (int(round(tone * n / self._rx_rate)) + n // 2) % n - n // 2  # wrap into [-n/2, n/2)
        self._actual_tone = cycles * self._rx_rate / n
        phase = 2j * np.pi * cycles * np.arange(n) / n
        self._raws = [self.SAMPLE_FORMAT.from_complex64((0.5 * np.exp(phase + 0.5j * np.pi * ch)).astype(np.complex64))
                      for ch in range(self.channels)]
        self._raw = self._raws[0]
        self._built = (n, self._raws)   # together: the streaming thread takes both at once

    def _deliver(self):
        """What a driver's streaming thread does with a transfer: every channel's block, each to its slot"""
        with self._deliver_lock:
            self._deliver_block()

    def _deliver_block(self):
        if self._stamp:   # a radio with a clock (as a USRP): its time of the stream's first sample
            self._stamp = False
            now = self._get_time() if self._start_at is None else self._start_at
            self._start_at = None
            for slot in range(len(self.rx_channels)):
                self.device.stamp_rx(now, slot)
        if self._pending_drop:
            due = [d for d in self._pending_drop if d[0] <= self._produced]
            self._pending_drop = [d for d in self._pending_drop if d[0] > self._produced]
            self._lose(sum(n for _, n in due))
        if self._synthetic:
            n = self._block
            x = self._synth(self._produced, n)
            raws = {ch: self.SAMPLE_FORMAT.from_complex64(self._received(x, ch)) for ch in set(self._heard_channels())}
        else:
            n, raws = self._built
        for slot, ch in enumerate(self._heard_channels()):
            self.device.dispatch_rx(raws[ch], None, slot)
        self._produced += n
        self.blocks += 1

    def _run(self):
        if self._start_at is not None:   # a timed start: nothing before the time
            while not self._stop.is_set() and self._get_time() < self._start_at:
                self._stop.wait(min(0.01, max(0.0, self._start_at - self._get_time())))
        if self._start_at is not None and self._air_rx is not None and self.realtime:   # (it hears the air from the time it started at)
            self._air_rx.anchor(self._start_at - self.air.latency, self._produced)   # (its first sample is the one at that time, `RxMeta.hw_time`)
            # A block is delivered as its last sample is taken, as a radio's transfer is: the first covers the time from the
            # start on, so it comes a block after it (what is transmitted meanwhile is in the air by the time it is mixed)
            self._stop.wait(self._block / self._rx_rate)
        next_t = time.perf_counter()
        while not self._stop.is_set():
            if self.stalled:
                began = time.perf_counter()
                while self.stalled and not self._stop.is_set():
                    self._stop.wait(min(0.01, max(0.0, self._stall_until - time.monotonic())))
                if self.realtime:   # what the radio produced meanwhile overflowed it
                    with self._deliver_lock:
                        self._lose(int((time.perf_counter() - began) * self._rx_rate))
                next_t = time.perf_counter()
                continue
            self._deliver()
            if self.realtime:
                next_t += self._block / self._rx_rate
                delay = next_t - time.perf_counter()
                if delay > 0:
                    self._stop.wait(delay)
                else:
                    self.max_lag = max(self.max_lag, -delay)
            else:
                time.sleep(0)  # let the consumer thread run

    def _open(self, serial_number=None, index=None, realtime=None, air=None, transmit=None, channels=None,
              block_samples=None, sample_format=None, tx_queue=None, **signal):
        """realtime, air, transmit, channels, block_samples, sample_format, tx_queue: as the constructor's (None: as it was given).
        signal: as `configure`'s (anything else raises TypeError). serial_number and index pick a unit on a radio: a sim
        is any unit asked for"""
        self._reshape(channels, block_samples, sample_format)
        self.configure(**signal)
        if realtime is not None:
            self.realtime = bool(realtime)
        if air is not None:
            self.air = self._air(air)
        if transmit is not None:
            self.transmit = bool(transmit)
        if tx_queue is not None:
            self.tx_queue = self._tx_seconds(tx_queue)
        if self.air is not None:
            self._air_rx = self.air.rx_channel(self.position, self.velocity, self.ref_ppm, self.phase_noise, self._seed, self._clock)   # (on the samples clock its sample 0 is at 0)
        dev = _samples.NullDevice()
        fmt = self.SAMPLE_FORMAT
        dev.set_format(fmt.kind, fmt.bits, fmt.storage, fmt.packed)
        self.device = dev
        self._rate_changed()   # a queue from the start, for pump()
        return dev
    def _close(self):
        if self.state["rx"]:
            self.stop_rx()
        self._stop_tx()   # (what its queue still holds never goes out)
        for tx in self._air_tx.values():   # (a transmission lasts until the sim is closed: a receiver behind hears it all)
            tx.close()
        self._air_tx = {}
        if self._air_rx is not None:
            self._air_rx.close()
            self._air_rx = None
        for tap in list(self._taps):   # (as `NativeDevice._close`: they don't outlive the radio)
            tap.close()
        self.device.close()
        self.disconnected, self._stall_until = False, 0.0   # opened again, it is plugged in

    def _start_rx(self):
        self._make_block()   # (for `realtime` and the rate as they are now)
        super()._start_rx()
        self._stamp = True
        if self._air_rx is not None and self.realtime:
            # A block is delivered as its last sample is taken (a radio's transfer): it covers the time just before, and
            # the air is heard `latency` late
            self._air_rx.anchor(time.time() - self._block / self._rx_rate - self.air.latency, self._produced)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="pysdrlib-sim", daemon=True)
        self._thread.start()
    def _stop_rx(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        super()._stop_rx()

    def _start_stream(self, at):
        self._start_at = at   # (the producer waits for it)
        self.device.start_rx()
    def _get_time(self):
        return time.time() - self._epoch
    def _set_time(self, seconds, at_pps):
        if self.air is not None:
            raise err.NotSupported("a simulated radio in an air keeps the air's time, the wall clock")
        self._epoch = (math.ceil(time.time()) if at_pps else time.time()) - seconds

    def _capabilities(self, caps):
        caps.hardware_time = True
        caps.sensors = ("ref_locked", "lo_locked")
        caps.timed_start = self.air is None or self._clock == "wall"
        caps.timed_tx = bool(self.transmit) and self.air is not None and self._clock == "wall"
        if caps.timed_tx:
            caps.tx_rx_latency = self.air.latency   # nominal: what the air itself adds (`measure_tx_rx_latency` finds the rest)
        caps.channels = {"rx": self.channels, "tx": self.channels if self.transmit else 0}
        caps.full_duplex = bool(self.transmit)
        if self.transmit:
            caps.gains["tx"] = {"PA": TX_GAIN}
        return caps
    def _set_rx_channels(self, channels):
        if self.state["rx"]:
            raise RuntimeError("stop_rx() before changing the channels")
        self._asked = tuple(channels)   # slot k carries what the k-th asked for hears (see `set_rx_order`)
    def _set_tx_channels(self, channels):
        pass

    # the transmit side: a sink that keeps what was written, at once or (`tx_queue`) as a radio's queue sends it
    def _start_tx(self):
        self._tx_start = self._tx_at   # (an air's transmit channel starts at it with its first write)
        if self.tx_queue is not None:
            self._txq = TxQueue(self.tx_queue, self._tx_rate_of, self._tx_send)
    def _stop_tx(self):
        queue, self._txq = self._txq, None
        if queue is not None:
            for ch, n in queue.close().items():
                self._tx_dropped[ch] = self._tx_dropped.get(ch, 0) + n
    def _tx_check(self):
        queue = self._txq
        if queue is not None and queue.error is not None:
            raise queue.error
    def _tx_rate_of(self, ch):
        return self.get_tx_sample_rate(ch) or self._rx_rate
    def _tx_write(self, samples, timeout, slot=0):
        ch = self.tx_channels[slot]
        queue = self._txq
        if queue is None:
            self._tx_send(ch, samples)
            n = len(samples)
        else:
            n = queue.put(ch, samples, timeout, self.QUEUE_SAMPLES // self.channels)
        self._tx_written[ch] = self._tx_written.get(ch, 0) + n
        return n

    def _tx_send(self, ch, samples):
        """`samples` go out on channel `ch`: into the air, or kept in `transmitted`"""
        scale = 10 ** ((self._tx_gain.get(ch, TX_GAIN.max) - TX_GAIN.max) / 20)
        samples = self._tx_flaws(np.asarray(samples, dtype=np.complex64))
        if self.air is None:
            x = np.array(samples, dtype=np.complex64)
            self._keep(ch, x * np.float32(scale) if scale != 1 else x)
            return
        rate = self._tx_rate_of(ch)
        freq = self.get_tx_freq(ch)
        freq = self._rx_freq if freq is None else freq
        tx = self._air_tx.get(ch)
        if tx is None:
            tx = self._air_tx[ch] = self.air.tx_channel(rate, freq, self._clock, self.position, self.velocity, self.ref_ppm, self.phase_noise, self._seed)
        if self._tx_start is not None:   # `start_tx(at=)`: this write is the first of a stream that leaves at that time
            tx.start_at(self._tx_start)
            self._tx_start = None
        tx.write(samples, rate, freq, scale=scale)

    def _keep(self, ch, x):
        """Add `x` to `transmitted`, dropping the oldest writes past the limit (a server's client writes without end)"""
        kept, most = self.transmitted[ch], self.TRANSMITTED_SAMPLES // self.channels
        if len(x) > most:
            x = x[-most:].copy()
        total = (self._tx_kept.get(ch, 0) if kept else 0) + len(x)   # (emptied by whoever reads it: count again)
        kept.append(x)
        drop = 0
        while total > most or len(kept) - drop > self.TRANSMITTED_BLOCKS:
            total -= len(kept[drop])
            drop += 1
        del kept[:drop]
        self._tx_kept[ch] = total

    def set_tx_pa_gain(self, gain=None, channel=0):
        """TX PA gain [dB], 0-47 in 1 dB steps (default 47: what is written goes out at full scale; each dB less, 1 dB
        down). None: the default. `channel`: which channel's. Returns the gain set"""
        self._ensure_open("set_tx_pa_gain")
        self._check_channel("tx", channel)
        return self._set_gain_stage("tx", "PA", gain, self._set_tx_pa_gain, channel)
    def _set_tx_pa_gain(self, gain, channel=0):
        self._tx_gain[channel] = gain
    def _tx_stats(self, slot=0):
        ch, queue = self.tx_channels[slot], self._txq
        written, pending = self._tx_written.get(ch, 0), 0 if queue is None else queue.pending(ch)
        sent = written - pending - self._tx_dropped.get(ch, 0)
        return {"written": written, "sent": sent, "underruns": 0, "pending": pending}

    def _set_rx_sample_rate(self, rate, channel=0):
        self._make_block()
        self._rate_changed()   # while receiving too, as on a radio: the queue and the watchdog are the rate's
        if self.state["rx"]:
            self._stamp = True   # the new queue gets the time again
    def _set_rx_freq(self, freq, channel=0):
        if self.retune_delay > 0 and self._sim_cf is not None:
            self._pending_cf = (self._produced + int(self.retune_delay * self._rx_rate), float(freq))
        else:
            self._sim_cf, self._pending_cf = float(freq), None

    # Generic gain splits a total across the stages; the stages are the device-specific controls.
    def _set_rx_gain(self, gain, channel=0):
        rtr = {"if": None, "bb": None}
        stages = self.CAPS.gains["rx"]
        if gain == "default":
            if_gain, bb_gain = stages["IF"].default, stages["BB"].default
        else:
            if_gain = min(gain, stages["IF"].max)
            bb_gain = min(gain - if_gain, stages["BB"].max)
        rtr["if"] = self.set_rx_if_gain(if_gain, channel=channel)
        rtr["bb"] = self.set_rx_bb_gain(bb_gain, channel=channel)
        return rtr
    def _set_rx_if_gain(self, gain, channel=0):
        self._gains[channel]["if"] = gain
    def _set_rx_bb_gain(self, gain, channel=0):
        self._gains[channel]["bb"] = gain
