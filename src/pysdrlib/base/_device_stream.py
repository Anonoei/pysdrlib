"""`Device`'s receive and transmit calls, and the receive hooks behind them"""
import contextlib
import time
from collections.abc import Sequence
from typing import Any, Literal, overload

import numpy as np
from numpy.typing import NDArray

from .. import err
from . import caps as _caps
from . import gain as _gain
from . import gainsearch as _gainsearch
from . import levels as _levels
from . import settings
from . import sweep as _sweep
from . import track as _track
from .rxstate import joined, offset_of, realigned
from .stream import RxEvent, RxMeta, RxStream, ShortRead, check_on_drop, gap_check


def _with(meta, **fields):
    """`dataclasses.replace` for an RxMeta, without its field walk and second `__init__` (a copy of the instance's
    attributes with `fields` set: every read makes one or two, and this is several times cheaper)"""
    new = object.__new__(RxMeta)
    d = new.__dict__
    d.update(meta.__dict__)
    d.update(fields)
    return new


class _Stream:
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
             latest: bool = False, port: Any = None, at_gain: float | None = None, progress: Any = None) -> Any: ...
    def read(self, count, timeout=None, meta=False, channel=None, on_drop=None, latest=False, port=None, at_gain=None,
             progress=None):
        """Exactly `count` samples (complex64), waiting for them. Raises err.Timeout after `timeout` seconds
        (None: wait as long as the device delivers; a stalled device raises err.StreamStalled).
        meta=True returns (samples, RxMeta): the first sample's index, where samples were lost, retunes...
        port: in place of `channel`, a named port of `rx_ports`, or several.
        at_gain: the total gain [dB] to put the samples on: what was received while the gain changed (tracking, a search,
        another program's change: the "gain" events of `RxMeta.events`) is scaled by what each stretch's gain was against it, so
        a signal that stays does not move as the gain follows it. The block's `RxMeta.gain_db` is then `at_gain`, and `gain_end_db` the gain it was received at, at its end. A program
        keeps the reference (the gain it began at); the first block read after a stream starts takes the gain then in effect
        for what came before its first change
        channel: one of `rx_channels` (default 0), or several (a sequence): then a (channels, count) array whose rows start at
        the same sample index (the same instant), and a list of RxMeta. (Samples one channel alone lost inside the block
        move the rest of its row: see its `gaps`.)
        on_drop="raise": raise err.Dropped if samples were lost inside this block (`RxMeta.gaps`), for a capture that
        must be contiguous; the exception carries the block (`.samples`, `.meta`, `.lost`). None: return it anyway.
        latest=True: the newest `count` samples at the current settings, for a display: what is queued before them
        is skipped, and so is everything from before the last change of a setting (a retune, a new rate or gain...) and
        its settling (`caps.retune_settle`); if not enough has arrived since, wait for it. The skipped samples are
        counted in `RxMeta.discarded`, not as gaps. A remote viewer learns of its controller's changes from the stream,
        so a read made as one is still on its way returns samples from before it, and `RxMeta.freq` says so
        progress: for a long read, `progress(done, count, samples)` is called after each piece (about 0.1 s of samples, at most
        `settings.device.PROGRESS_BLOCK`) with what has been read so far and the piece just read; it returns True to end the read
        there (what was read is returned, fewer than `count`). The result is the whole, its `RxMeta` joined (`RxMeta.join`).
        One channel. With `latest`, the first piece is the newest there is and the rest follow it"""
        if progress is not None:
            return self._read_progress(count, timeout, meta, channel, on_drop, latest, port, at_gain, progress)
        check_on_drop(on_drop)
        try:
            if not meta and at_gain is None:
                if self._gain_seen:
                    self._gain_seen.clear()   # (the gain is not followed through a read that has no meta: the next one starts from the radio's)
                return self._read(count, timeout, False, channel, on_drop, latest, port)
            samples, metas = self._on_gain(self._read(count, timeout, True, channel, on_drop, latest, port), channel, port,
                                           None if at_gain is None else float(at_gain), latest)
            return (samples, metas) if meta else samples
        except err.StreamStalled as exc:
            self._announce_stall(exc, None if channel is None or port is not None else channel if np.isscalar(channel) else channel[0])
            raise

    def _read_progress(self, count, timeout, meta, channel, on_drop, latest, port, at_gain, progress):
        """`read(progress=)`: the read in pieces, each told to `progress`, as one block"""
        if (channel is not None and not np.isscalar(channel)) or (port is not None and not isinstance(port, str)):
            raise err.InvalidValue("read: progress is for one channel")
        count = int(count)
        ch = 0 if channel is None else channel
        rate = self.get_rx_sample_rate(ch) or self.caps.default_rate or 1e6
        piece = max(1, min(int(rate * 0.1), settings.device.PROGRESS_BLOCK))
        parts, metas, done = [], [], 0
        while done < count:
            x, m = self.read(min(piece, count - done), timeout, True, channel, on_drop, latest and not parts, port, at_gain)
            parts.append(x)
            metas.append(m)
            done += len(x)
            if progress(done, count, x) is True:
                break
        samples = np.concatenate(parts) if parts else np.empty(0, np.complex64)
        return (samples, RxMeta.join(metas)) if meta else samples

    def _gain_start(self, ch, m, latest=False):
        """The total gain [dB] at the first sample of the block `m` of channel `ch` as this device's reads followed it (None: the
        radio has no gain to say)"""
        start = self._gain_seen.get(ch)
        changes = _levels.gain_changes(m)
        if start is None or ((latest or m.discarded) and not changes):
            # (the first block, or samples were skipped: a gain change among them is not in this block's events, so it began
            # at the radio's gain now, nothing having changed since)
            start = changes[0][1] if changes and start is None else self._gain_now(ch)
        return start

    def _gain_now(self, ch):
        """The total receive gain now, for a block's start gain (a remote device: as it was said a moment ago, not asked each read)"""
        return self.get_rx_gain_db(channel=ch)

    def _on_gain(self, out, channel, port, ref, latest=False):
        """A read's (samples, meta) with each block's `gain_start_db` and `gain_end_db`, and put on gain `ref` (`read(at_gain=)`)
        unless that is None"""
        samples, metas = out
        chans = (0 if channel is None else channel) if port is None else self._port_channels(port, channel)
        many = not np.isscalar(chans)
        chans = tuple(chans) if many else (chans,)
        rows = samples if many else samples[None]
        metas = list(metas) if many else [metas]
        for i, (ch, m) in enumerate(zip(chans, metas)):
            try:
                start = self._gain_start(ch, m, latest)
            except (err.Error, TimeoutError, OSError):   # (a radio that can't say its gain: a read that only wants the samples goes on)
                if ref is not None:
                    raise
                continue
            if start is None:
                continue
            changes = _levels.gain_changes(m)
            if ref is None:
                self._gain_seen[ch] = changes[-1][1] if changes else start
                metas[i] = _with(m, gain_start_db=start, gain_end_db=self._gain_seen[ch])
            else:
                rows[i], self._gain_seen[ch] = _levels.to_gain(rows[i], m, start, ref)
                metas[i] = _with(m, gain_db=ref, gain_start_db=start, gain_end_db=self._gain_seen[ch])
        return (rows if many else rows[0]), (metas if many else metas[0])

    def put_on_gain(self, samples, meta, ref_db, actual=False):
        """Samples of a block already read (one channel's, as received) as they would have been at `ref_db` of total gain: each stretch
        scaled by what its gain was against it, from `RxMeta.gain_start_db` (set on every block read with `meta=True`) and the
        block's gain events. actual: by the gains the radio really has (`set_gain_table`, `get_rx_gain_error_db`) in place of those it
        reports. For a program that keeps the samples as received too (peak and clip detection, recording). Raises
        `err.NotSupported` for a block with no `gain_start_db`"""
        if not isinstance(meta, RxMeta):
            raise TypeError(f"put_on_gain takes the RxMeta of the block, not {type(meta).__name__}")
        if meta.gain_start_db is None:
            raise err.NotSupported("put_on_gain: the block has no gain_start_db (read it with meta=True from a radio with a gain)")
        adjust = None
        if actual:
            adjust = lambda g: g + self.get_rx_gain_error_db(meta.channel, g)
        return _levels.to_gain(np.asarray(samples), meta, meta.gain_start_db, float(ref_db), adjust)[0]

    def _read(self, count, timeout, meta, channel, on_drop, latest, port):
        if port is not None:
            channel = self._port_channels(port, channel)
        elif channel is None:
            channel = 0
        if latest:
            self._skip_to_latest(int(count), (channel,) if np.isscalar(channel) else tuple(channel))
        if not np.isscalar(channel):
            out, metas = self._read_aligned(int(count), timeout, True, tuple(channel))
            self._delivered(tuple(channel), out, metas, on_drop)
            return (out, metas) if meta else out
        out = np.empty(int(count), dtype=np.complex64)
        m = self._read_into(out, timeout, channel)
        self._delivered((channel,), out[None], [m], on_drop, one=m)
        return (out, m) if meta else out

    def _delivered(self, channels, samples, metas, on_drop=None, one=None, check=True):
        """What a read does with what it returns: announce the metadata, report gaps to `on_drop` (`check`), and feed the
        trackers. `samples` is (channels, n); `one` is the single channel's RxMeta, when it read one"""
        self._announce(metas if one is None else one)
        if check:
            gap_check(on_drop, samples[0] if one is not None else samples, metas if one is None else one)
        if self._trackers:
            self._track_read(channels, samples, metas)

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
        try:
            m = self._read_into(out, timeout, channel)
        except err.StreamStalled as exc:
            self._announce_stall(exc, channel)
            raise
        self._delivered((channel,), out[None], [m], on_drop, one=m)
        return (len(out), m) if meta else len(out)
    def stream(self, count, timeout=None, meta=False, channel=0, flush=True, on_drop=None, latest=False, stop=None,
               cut=False, heard=None, context=False):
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
        block has one of each (`RxMeta.freq`, `.rate`)
        heard: kinds of `on_event` ("stall", "unlocked", "locked"...) to collect for the loop: each block's `RxMeta.heard` has
        the events of those kinds heard since the last one, `RxEvent`s with the stream's `index`, so a program places them
        in what it reads without a listener of its own (`s.heard`: those no block has carried, after the loop ends)
        context: `RxMeta.context` is `get_rx_context(channel)` on each channel's first block and on any block a setting changed
        in (`RxMeta.events`), so a recording keeps how its samples were received without asking at each block. Its
        frequency and rate are those of the block's first sample (a piece `cut` at a retune says where it was), the rest as of
        when the block was read"""
        check_on_drop(on_drop)
        return RxStream(self, count, timeout, meta, channel, flush, on_drop, latest, stop, cut, heard, context, block=self._stream_block)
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
                self._delivered((channel,), x[None], [m], one=m, check=False)
                return x, m
            x, metas = self._read_aligned(count, timeout, True, tuple(channel), until=until)
            self._delivered(tuple(channel), x, metas, check=False)
            return x, metas
        except ShortRead as short:
            if not ended[1] or not np.isscalar(channel) or short.meta is None:
                return None
            self._announce(short.meta)
            return short.samples, short.meta
        except err.StreamStalled as exc:
            self._announce_stall(exc, channel if np.isscalar(channel) else channel[0])
            raise
    def stimulate(self, burst, tail=0.01, timeout=None, clean=False, channel=0, restore=True):
        """Transmit `burst` once, at the receive sample rate, and receive what comes back: `(samples, meta)` of a read that
        began before the burst left and ends `tail` seconds after it, so the radio's own latency and a device under test's
        delay are inside it. The burst goes out at a time of the radio's clock where it keeps one (`caps.timed_tx` and
        `timed_start`: a USRP), so the delay is the same every time; any other radio starts it by the host's clock, within
        what that allows (`tx_pipeline`). Over a server both starts wait for the round trip more (measured when it is called: the burst
        is written from here), so the burst is in the window; a radio with a clock is as exact as it is locally, and one without
        carries the network's jitter. The transmit gain is the radio's own setting, and the transmitter must be cabled
        to what it should reach.

        clean: the transmitter is calibrated first where it can be (`set_tx_quality("clean")`), at the price of a carrier pulse
        before the burst; else "quiet". restore: receiving again after, as it was before (the stream is restarted by a
        stimulus). `err.Busy` while transmitting already, `err.NotSupported` on a receiver"""
        self._ensure_open("stimulate")
        caps, cfg = self.caps, settings.stimulus
        if not caps.channels.get("tx"):
            raise err.NotSupported(f"{type(self).NAME} can't transmit")
        if self._state["tx"]:
            raise err.Busy("stimulate: the radio is transmitting already")
        burst = np.ascontiguousarray(burst, dtype=np.complex64)
        fs = float(self.get_rx_sample_rate(channel))
        timeout = timeout or max(2.0, 4 * (len(burst) / fs + tail))
        timed = bool(caps.timed_tx and caps.timed_start)
        net = self._stimulus_network()
        lead = {True: cfg.LEAD_TIMED, False: cfg.LEAD_UNTIMED}[timed] + net
        if abs(float(self.get_tx_sample_rate(0)) - fs) > 1e-6 * fs:
            self.set_tx_sample_rate(fs, 0)
        quality = {True: "clean", False: "quiet"}[bool(clean)]
        if self.get_tx_quality() != quality:
            self.set_tx_quality(quality)
        was, channels = self._state["rx"], self._rx_channels
        if was:
            self.stop_rx()
        try:
            if timed:
                # (a host so busy that the burst could not be written before it was due, or that it left late, starts again,
                # further ahead: the burst would otherwise leave late, its delay not the same every time)
                for attempt in range(cfg.ATTEMPTS):
                    at = self.get_time() + cfg.START_IN * 2 ** attempt + net
                    try:
                        self.start_rx(channels=channels, at=at)
                        self.start_tx(at=at + lead)
                        if self.get_time() < at + lead - cfg.WRITE_BY:
                            self.write(burst, timeout=timeout)
                            self.stop_tx(drain=True)   # (a burst the radio found late says so here)
                            break
                        why = "was too late to write the burst"
                    except err.Late as exc:
                        why = str(exc)
                    if attempt + 1 == cfg.ATTEMPTS:
                        raise err.Late(f"stimulate: the start {why}; this computer is too busy for a timed stimulus")
                    self.log.debug("stimulate: the start %s: again, further ahead", why)
                    if self._state["tx"]:
                        self.stop_tx()
                    if self._state["rx"]:
                        self.stop_rx()
            else:
                self.start_rx(channels=channels)
                self.start_tx()
                self.write(burst, timeout=timeout)
                self.stop_tx(drain=True)
            count = int((lead + tail) * fs) + len(burst) + int(cfg.PAD * fs)
            out = self.read(count, timeout=timeout, meta=True, channel=channel)
        finally:
            if self._state["tx"]:
                self.stop_tx()
            if self._state["rx"]:
                self.stop_rx()
            if was and restore:
                self.start_rx(channels=channels)
        return out

    def _stimulus_network(self):
        """Seconds a stimulus allows for the path to the radio (0: this machine's own): a remote device's round trip"""
        return 0.0

    def sweep(self, start, stop=None, step=None, count=65536, timeout=None, meta=False, channel=0, repeat=False,
              offset=0.0, skip=0, on_drop=None, retries=3, gain=None, like=None, find=None, keep=None, reduce=None, block=None):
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
        and stops it again when the sweep ends (or the loop breaks); a running stream that doesn't carry `channel` gets it added
        (`set_rx_channels`, a gap in the stream, which keeps it). The radio is tuned back to where it was when the sweep ends (the settling skipped, `flush=True`, where the stream goes on).
        gain: what `set_rx_gain` takes, set once, after the first retune (a fraction is of the range there, where it
        follows the frequency: `caps.gain_follows_freq`); "auto" (or "auto-clip"): `find_gain` at each step. With `meta`, each step's
        `RxMeta.gain_db` is the total gain it was received at
        With `meta`, each step's `RxMeta.clip` is the share of its samples at full scale (`gain.clip_fraction`), counted as read,
        before the `offset` shift.
        like: another channel to sweep as: `channel` takes its antenna choice (auto stays auto, a named port is the same
        port) and its gain (a tracking mode is a search at each step), unless `gain` says one.
        find: for `gain="auto"` or `"auto-clip"`, the options of each step's `find_gain`: a dict of `max_clip`, `clip_level`,
        `headroom_db`, `count`, `confirm`, `knee_margin_db` or `seconds`.
        With `gain="auto"` (or "auto-clip") or `keep`, a step that clips (`find`'s `max_clip` and `clip_level`) is read again, the
        gain stepped down 3 dB at a time (at most 8), so what is yielded does not.
        keep: hold the gain from step to step, for a sweep that goes on (`repeat`): True, or {"step_db": 3.0, "up_every": 8}.
        `gain` is set (or searched for, "auto") at the first step only; a step that clips has its gain stepped down by
        `step_db` and is read again; every `up_every` steps one `step_db` more gain is tried, and kept unless that step clips.
        reduce: take each step's `count` samples in pieces of `block` (default `settings.sweep.BLOCK`) instead of one array, for a
        dwell too long to hold: `reduce(blocks)` is called with an iterator of the step's blocks (shifted back by `offset`, as a step's
        samples are) and what it returns is yielded in place of the samples (a power spectrum summed over the blocks, say; with `meta`,
        `RxMeta` is the step's first block's, its `count` the whole step's). `gain="auto"` and `keep` still judge the step, by the share of
        the samples it clipped across the blocks, and read it again (calling `reduce` again) as they do. `on_drop="retry"` too"""
        return _sweep.sweep(self, start, stop, step, count, timeout, meta, channel, repeat, offset, skip, on_drop,
                              retries, gain, like, find, keep, reduce, block)
    def find_gain(self, channel=0, count=65536, max_clip=_gain.MAX_CLIP, clip_level=_gain.CLIP_LEVEL, headroom_db=None, confirm=None,
                  timeout=None, skip=0, capture=None, goal="clip", report=False, knee_margin_db=6.0, near=None, seconds=None,
                  signal=None, empty=None):
        """The highest receive gain at which the signal doesn't clip (or with goal="snr", the least below it with the
        best SNR), found by bisecting the gains the device can set (clipping only grows with gain), and set. Returns it
        as a fraction of the gain range:

            sdr.find_gain()                        # -> 0.62: channel 0's gain, now in effect
            sdr.find_gain(channel=[0, 1])          # -> {0: 0.62, 1: 0.71}: each channel's, from aligned reads

        At each step the gain is set (skipping its settling, `flush=True`), `skip` more samples are discarded, and
        `count` are read; a block clips when more than `max_clip` of its samples have I or Q at `clip_level` of full
        scale or beyond (`clip_fraction`), or when 8 within 64 samples do: a burst, however long the block. Where a DDC makes the rate (`ddc`), it counts the
        samples at full scale going into it too: a strong signal outside the band it keeps still overloads the converter, and
        its distortion lands inside. For a bursty signal (TDMA, WiFi, BLE...) `count` must span a burst: a window that misses
        them reads as clean. confirm: then read this many samples (default 4 * count) at the gain found, and step down
        while that clips. headroom_db: back off this much below the gain found. None (the default): 6 dB where the signal
        comes and goes (its loudest 256 samples 6 dB or more over its quiet ones), as a later burst may be stronger than
        any seen, and none where it is steady; 0: the highest that doesn't clip, whatever the signal. A burst under 8 samples passes as clean (unless it
        is more than `max_clip` of a block); a `max_clip` of 0.125 or more tolerates impulses of 8.
        Channels whose gain is one setting (`caps.shared["gain"]`) get the gain at which none clips.
        The gain mode is set to "manual" (an AGC would undo it). Starts receiving if it wasn't, and stops it again; when
        already receiving, the channels must be among `rx_channels`. The result holds while the signal stays as it was.
        capture: also return this many samples received at the gain returned, as (gain, samples): if they clip, the gain
        is stepped down and they are read again. For several channels, samples are (channels, count).
        near: a gain (dB; for several channels, one for all or {channel: dB}) to start the search from, as the last one
        found on a nearby frequency (`sweep(gain="auto")` passes it): from there it widens (1, 2, 4... settings) until
        the gain that clips is bracketed, then bisects. Two or three reads where the result hasn't moved, instead of
        the ~log2(settings) of starting from the most gain.

        signal, empty: two bands, (low, high) in Hz over the air, where the signal is and where there is none (a channel and the guard
        band beside it): the gain below the ceiling (as goal="snr" has it) at which `signal` stands highest over `empty`, less
        the strongest line in `empty` that shows at that gain and not at all the ones tried (distortion and spurs that come
        with gain). Gains up to the ceiling that doesn't clip are tried (`settings.gain.LADDER` of them) and the least of those
        scoring within 0.5 dB of the best is set; `report` has the floor of `empty` at each. They come together and
        imply goal="snr" (the model of the noise is not used).

        goal="snr": the gain that doesn't clip (less `headroom_db`) is a ceiling, not the aim. Past a point more gain buys no SNR: the noise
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
        The floor is the median bin of the quiet stretches of each read (`gain.quiet_floor`: bursts with gaps of 320
        samples or more don't raise it; `count` has to span a gap, as it has to span a burst. Where the floors along the
        gains can't be of one signal, the bursts are longer than `count`, and the search goes again with reads of 0.25 s,
        at most 4 Mi samples),
        leaving DC out; a signal that is always there over more than half the band reads as the floor. Where there are
        strong signals, their own SNR is the check on the knee: if it still grows past it (a busy band, or a radio whose
        floor the model misreads), the gain goes up to where it stops (`gain.plateau`: fitted, as one read's SNR moves
        a dB or two). Spurs of the radio's own (clocks, the ADC: they don't grow with the gain) are left out of that,
        and listed in `report`'s `spurs_hz`. On a radio with several
        stages, the splits of the gain chosen are compared, and the one with the least noise for the gain kept, if
        it beats the radio's own split by over 0.5 dB, twice, by the gain the strong signals show (`gainsearch.best_split`:
        gain nearer the antenna lowers the
        noise figure, where the antenna's noise doesn't dominate); the split set is `report`'s `stages_db`. A later
        `set_rx_gain` puts the radio's own split back. DC offset and LO leakage don't go with gain: `report`'s `dc_db` says how
        strong they are, and `dc_correction` (or the radio's own, or tuning off the signal: `sweep(offset=)`)
        removes them (at over 10 dB, it says so in the log). It takes about a dozen reads of `count` more than
        goal="clip" (the clip search's reads serve as the floor's where they fall near the gains it wants).
        report: return a `gain.GainReport` (for several channels, one for each) instead of the fraction: the gain, the
        ceiling, and with goal="snr" the knee, the floors measured, the SNR given up, distortion and DC
        seconds: how long each look is, instead of `count` (at the sample rate, as `set_rx_gain_mode(seconds=)` has it: no fewer
        samples than a floor can be taken from, no more than `settings.track.MOST`)"""
        channels = (channel,) if np.isscalar(channel) else tuple(channel)
        count = _track.look_count(self, channels, count, seconds)
        before = {ch: self.get_rx_gains_db(channel=ch) for ch in channels} if self._state["rx"] else {}
        found = _gainsearch.find_gain(self, channel, count, max_clip, clip_level, headroom_db, confirm, timeout, skip, capture,
                                   goal, report, knee_margin_db, near, signal, empty)
        self._mark_found_gains(before)
        return found

    def _mark_found_gains(self, before):
        """Say in the stream where a search left a gain it changed: every setting it made was flushed past, so none is
        an event by itself. before: {channel: its stages' gains before the search}"""
        for ch, was in before.items():
            if ch in self._rx_channels and self.get_rx_gains_db(channel=ch) != was:
                # (just past the flush: a remote client applies a change before the flush that came with it)
                note = (self._rxstate.discard + 1, "gain", self.get_rx_gain_db(channel=ch), ch)
                if note not in self._rxstate.events:   # (a flushed setting said it already)
                    self._rxstate.record(*note)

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
        """How many samples of the stream after a change may still be settling"""
        return int(self.caps.retune_settle * (self._now_rate or 0)) + self._in_flight()

    def _in_flight(self):
        """The samples of the stream that were on their way when a setting changed: `caps.retune_samples`, which are the
        hardware's (a driver whose stream is slower than its hardware says how many that comes to)"""
        return int(self.caps.retune_samples)

    def _rx_lost(self):
        """Why the device is known to be gone (unplugged...), or None, saying what to do about it. A driver that can tell
        overrides it, so `read` raises err.Lost, not err.StreamStalled after `stall_timeout`"""
        return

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
        skipping, scratch = False, None   # (the last read was all before the discard point)
        while got < count:
            if not state["rx"]:
                self._rx_not_started()
            left = None if deadline is None else deadline - time.monotonic()
            # Past a flush or settling, a read of a few samples must not skip those a few at a time: take them in blocks.
            # Only once a read has been all skipped, which leaves the discard point's distance exact
            buf, at = out, got
            if skipping:
                ahead = max(self._rxstate.discard, skip_to) - self._rxstate.expected(channel)
                if ahead > count:
                    if scratch is None:
                        scratch = np.empty(settings.device.SKIP_BLOCK, dtype=np.complex64)
                    buf, at = scratch[:ahead], 0
            try:
                n, idx = self._rx_read_into(buf[at:], tick if left is None else max(0.0, min(tick, left)), slot)
                if n == 0:
                    self._rx_idle()
            except err.Lost as exc:   # the end of the stream: what this read had goes with the error, as read returns it
                self._finish(out[:got], channel)
                exc.samples = out[:got].copy()
                exc.meta = self._meta(first, got, channel, gaps, discarded) if got else None
                raise
            if until is not None and got + n < count and until(not n):
                if n and buf is out:   # (given up with these just read: they are for the next read, were there one)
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
            n, idx, skipped = self._rxstate.accept(buf, at, n, int(idx), channel, skip_to, gaps)
            discarded += skipped
            skipping = not n
            if not n:
                continue
            if buf is not out:   # samples lost meanwhile took the stream past the discard point: these are wanted
                if n > count:    # (more than this read: the rest count as skipped by the next)
                    self._rxstate.discard_before(idx + n)
                    n = count
                out[:n] = buf[:n]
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

    def _rx_overload_counts(self):
        """{channel: (over, total)}: the converter's samples at full scale counted so far, where a DDC takes them (what a
        server sends its clients for their `take_rx_overload`). {}: none counted"""
        return {}

    def _meta(self, first, count, channel, gaps, discarded):
        meta = self._rxstate.meta(first, count, channel, gaps, discarded, rate=self._now_rate, freq=self._now_freq,
                                  position=lambda: self._read_position(self._slot(channel)))
        self._refresh_locks(trigger=self._lock_fresh or bool(meta.gaps or meta.events))
        self._lock_fresh = False
        if self._ref_now is not None:
            meta = _with(meta, ref_locked=self._ref_now)
        seen = self.take_rx_overload((channel,), "read")
        if seen is None:
            return meta
        if channel in self._overload_stale:   # (the count takes in what a flushed change skipped, at the setting before)
            self._overload_stale.discard(channel)
            return meta
        if seen[0] > settings.native.OVERLOAD_WARN and not self._overload_warned:
            self._overload_warned = True
            self.log.warning("the converter is overloaded: %.2g%% of its samples are at full scale (a strong signal, maybe "
                             "outside the band you receive): lower the gain (`find_gain`)", 100 * seen[0])
        return _with(meta, overload=seen[0])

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
        self._control_rev += 1   # (a setting changed under a stream is a control changed: `get_controls_revision` counts it)
        total, _ = self._rx_position()
        mark = total if at is None else min(at, total)
        for ch in (channels if channels is not None else (channel,)):
            if ch in self._rx_channels:
                self._rxstate.record(mark, kind, value, ch)
        if flush:
            for slot in range(len(self._rx_channels)):
                self._rx_flush(slot=slot)
            self._rxstate.discard_before(total + self._settle_samples())
            self._overload_stale = set(self._rx_channels)

    def _control_changed(self, kind, value, channel=0):
        """A control of the radio was set (`kind`: the key `pysdrlib.controls` knows it by): counted in `get_controls_revision`, and
        said in the stream where it is receiving, else to `on_event` listeners at once"""
        self._control_rev += 1
        if self._state["rx"]:
            self._note(kind, value, channel, False)
        else:
            self._emit(RxEvent(kind, channel, 0, value=value, time=time.monotonic()))

    def get_controls_revision(self) -> int:
        """How many times a control was set on this radio (by any program: a radio on a server counts those of its
        controller; a frequency, rate, gain, antenna or bandwidth counts while a stream runs): a program that shows the controls rebuilds them when it changes, instead of asking again on a timer"""
        return self._control_rev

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
            if "rx" in hit and flush and not self._state["rx"]:
                self._tuned_at = time.monotonic()   # (the settling runs on into a stream started soon after: `start_rx`)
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
        try:
            queued = self._txstate.write(x, slots, timeout, put=self._tx_write, check=self._tx_check,
                                         transmitting=lambda: self._state["tx"], gone=self._tx_gone, stall=self.stall_timeout,
                                         rate=lambda: self.get_tx_sample_rate(self._tx_channels[slots[0]]) or self._now_rate,
                                         name=type(self).NAME, held=self._tx_held_left)
        except err.StreamStalled as exc:
            self._announce_tx_stall(exc)
            raise
        self._announce_tx()
        return queued

    def write_burst(self, samples, at=None, channel=None, timeout=None):
        """Transmit `samples` once and stop: `start_tx(at=at)` (a time of the clock `start_tx` takes: see `sample_time`; None: now),
        `write`, then `stop_tx(drain=True)` so the burst goes out whole. channel: one of `tx_channels`, or several with a
        (channels, n) array (default: channel 0). Returns how many samples (per channel) were queued. A start already past
        raises `err.Late`. Not while transmitting already (`err.Busy`)"""
        x = np.asarray(samples, dtype=np.complex64)
        chans = (0,) if channel is None else ((channel,) if np.isscalar(channel) else tuple(channel))
        self.start_tx(channels=chans, at=at)
        try:
            queued = self.write(x, timeout=timeout, channel=chans if len(chans) > 1 else chans[0])
            self.stop_tx(drain=True)
        finally:
            if self._state["tx"]:
                self.stop_tx()
        return queued

    def _tx_gone(self, exc):
        """A transmit stream stalled: raise err.Lost instead of `exc` when the device is known to be gone"""
        why = self._rx_lost()
        if why:
            raise err.Lost(f"{type(self).NAME}: {why}") from exc
    def tx_pipeline(self, channel=0) -> dict:
        """How long a sample written takes to reach the air at the transmit rate now, as a dict of three delays [s] and
        their sum, `total`: `queue`, the most `write` queues ahead of the radio; `in_flight`, what the vendor library and USB hold
        once it is empty; `tail`, what a partly filled transfer waits beyond that. The same on every radio: what
        `stop_tx(drain=True)` waits for, and how far ahead of the air a change of frequency or gain lands without
        `after_queued`"""
        rate = self.get_tx_sample_rate(channel) or self._now_rate or self.caps.default_rate
        cls = type(self)
        queue, in_flight, tail = cls.TX_BUFFER_SECONDS, self.TX_IN_FLIGHT / rate, cls.TX_TAIL_SECONDS
        return {"queue": queue, "in_flight": in_flight, "tail": tail, "total": queue + in_flight + tail}

    def get_tx_stats(self, channel=None):
        """The transmit stream's counts for a channel (default: its first): written, sent, underruns, pending..."""
        slot = 0 if channel is None else self._tx_channels.index(channel)
        return self._tx_stats(slot=slot)

    def _channel_list(self, direction, channels):
        try:
            chs = (int(channels),) if np.isscalar(channels) else tuple(int(c) for c in channels)
        except (TypeError, ValueError, OverflowError):
            raise err.InvalidValue(f"{direction} channels {channels!r}: channel numbers") from None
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
