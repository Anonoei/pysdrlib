"""Record a radio to a file: `pysdrlib.record`, what `pysdrlib record` runs

    with pysdrlib.open("sim") as sdr:
        sdr.initialize(freq=433.92e6, rate=2e6)
        done = pysdrlib.record(sdr, "capture.sigmf", "ci8", seconds=10, gain="auto", headroom_db=6)
    print(done.samples, done.clipped, done.lost)

It takes any opened and configured `Device`, here or on a server. `progress` is called with the `Recording` so far after
each block, and stops the recording by returning True:

    from pysdrlib.status import Status

    now = []
    with Status(lambda: f"{now[-1].samples:,} samples" if now else "starting") as status:
        pysdrlib.record(sdr, "out.cfile", size=500_000_000, progress=lambda r: (now.append(r), status.update()) and None)

`pysdrlib.units` reads times and sizes written as people write them.
"""
import contextlib
import signal
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np

from . import err, logger, settings
from .base import gainsearch as _capture
from .file.replay import check_not_the_recording
from .file.sink import FileSink

_log = logger.new("recording")

__all__ = ["record", "Recording"]


def gain_timeout(sdr, channel, timeout):
    """What each of `find_gain`'s reads may take: its longest (4 blocks) at the sample rate, and `timeout` more"""
    return timeout + 4 * settings.recording.CHUNK_SAMPLES / (sdr.get_rx_sample_rate(channel) or 1e6)

@dataclass
class Recording:
    """How far a recording is (`progress`), and what it came to (`record`'s return). One object, updated as it goes.

    path: the sample file; samples, bytes: what is in it; elapsed: seconds; fraction: 0 to 1 of the nearest stop (None:
    there is none); peak: the largest |I| or |Q| of the newest block, full scale 1 (None without `progress`); clipped:
    samples saturated in the file; lost: samples missing from the stream; gain: the fraction `gain="auto"` set.

    Recording several channels, this one sums them up (samples: of each; bytes, clipped, lost: of all; path: the name
    given, not a file) and `channels` has each channel's own, in the order asked for. channel: which this one is"""
    path: Path
    sigmf: bool = False
    samples: int = 0
    bytes: int = 0
    elapsed: float = 0.0
    fraction: Optional[float] = None
    peak: Optional[float] = None
    clipped: int = 0
    lost: int = 0
    gain: Optional[float] = None
    channel: Optional[int] = None
    channels: tuple = ()

def _channel_path(path, ch, name=None):
    """cap.sigmf -> cap-ch0.sigmf (cap-H.sigmf for the name "H")"""
    path = Path(path)
    return path.with_name(f"{path.stem}-{'ch' + str(ch) if name is None else name}{path.suffix}")

def _read_block(sdr, chans, channel, count, wait):
    """`read` up to `count` samples (with their meta), waiting up to `wait` seconds. What is queued of a stream that has
    gone quiet is read as a shorter block: a `read` of all of `count` from one that ended would fail, losing it"""
    deadline = time.monotonic() + wait
    queued, since, n = 0, 0.0, count
    while sdr.state["rx"]:   # (else `read` says what is wrong)
        ready = min(sdr.wait_available(min(0.05, max(0.0, deadline - time.monotonic())), ch, count) for ch in chans)
        now = time.monotonic()
        if ready >= count:
            break
        if ready != queued:
            queued, since = ready, now
        if ready and (now - since >= 0.2 or now >= deadline):
            n = ready
            break
        if not ready:
            try:   # one sample, so a device that is gone raises now, with nothing of a block to lose
                return sdr.read(1, timeout=0, meta=True, channel=channel)
            except err.Timeout:
                if now >= deadline:
                    raise err.Timeout(f"{type(sdr).NAME}: got 0 of {count} samples in {wait:g}s") from None
    return sdr.read(n, timeout=max(0.0, deadline - time.monotonic()), meta=True, channel=channel)

@contextlib.contextmanager
def _signals_held():
    """A Ctrl-C (or another signal the program handles) arriving in here is handled on the way out, so that what is
    written to the files is also counted. A second one is handled at once (should a write hang)"""
    before, pending = {}, []

    def hold(signum, frame):
        if pending:
            before[signum](signum, frame)
        pending.append((signum, frame))
    try:
        if threading.current_thread() is threading.main_thread():   # (only it takes signals, or may say how)
            for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"):
                signum = getattr(signal, name, None)
                if signum is not None and callable(handler := signal.getsignal(signum)):
                    before[signum] = handler
                    signal.signal(signum, hold)
        yield
    finally:
        for signum, handler in before.items():
            signal.signal(signum, handler)
    if pending:
        signum, frame = pending[0]
        before[signum](signum, frame)

def _check_stop_and_gain(samples, seconds, size, progress, gain, headroom_db, stop=None):
    """The stop and gain arguments' errors; whether `gain` is "auto" or "auto-clip" """
    if samples is None and seconds is None and size is None and progress is None and stop is None:
        raise ValueError("give a stop: samples, seconds, size, a stop event, or a progress that returns True")
    if stop is not None and not callable(getattr(stop, "is_set", None)):
        raise ValueError(f"stop is an Event (anything with is_set()), not {stop!r}")
    auto = gain in _capture.AUTO if isinstance(gain, str) else False
    if headroom_db and not auto:
        raise ValueError("headroom_db goes with gain='auto' or 'auto-clip'")
    return auto

def _check_not_playing(sdr, names, sinks):
    playing = sdr.file   # (the `file` driver: the recording it plays)
    if playing is not None:
        for name, sink in zip(names, sinks):
            for written in (sink.path, sink.meta_path):
                if written is not None:
                    check_not_the_recording(playing, written, name="path", doing="recording")

def _sample_limit(sink, samples, size):
    """The most samples to record (None: no limit) from `samples` and `size` bytes of `sink`'s format"""
    width = sink.fmt.bytes
    if size is None:
        return samples
    if size < width:
        raise ValueError(f"size {size} bytes holds no {sink.fmt.name} sample ({width} bytes)")
    fits = int(size // width)
    return fits if samples is None else min(samples, fits)

def _apply_gain(sdr, gain, auto, chans, multi, headroom_db, timeout, parts):
    if auto:
        found = sdr.find_gain(channel=chans if multi else chans[0], headroom_db=headroom_db,
                              timeout=gain_timeout(sdr, chans[0], timeout), goal=_capture.AUTO[gain])
        for part in parts:
            part.gain = found[part.channel] if multi else found
    elif gain is not None:   # (flush: what a running stream has queued was received at the old gain)
        for ch in chans:
            sdr.set_rx_gain(gain, channel=ch, flush=True)

def _set_contexts(sdr, sinks, chans):
    """The chain, reference and gains: only the metadata keeps them"""
    for sink, ch in zip(sinks, chans):
        try:
            sink.set_context(sdr.get_rx_context(ch))
        except err.NotSupported as e:   # (a server too old to say: the recording goes without it)
            _log.info("recording without the receive context: %s", e)

def _sum_parts(out, parts):
    out.bytes, out.clipped, out.lost = (sum(getattr(p, k) for p in parts) for k in ("bytes", "clipped", "lost"))

def _close_sinks(opened):
    """Close each, whatever the others do; the first failure (None: none)"""
    failed = None
    for sink in opened:
        try:
            sink.close()
        except Exception as e:
            _log.error("closing %s: %s", sink.path, e)
            failed = failed or e
    return failed

def _record_loop(sdr, sinks, parts, out, chans, channel, multi, limit, seconds, timeout, rate, block, start, progress):
    """Read blocks into the sinks until a stop (the hot loop of `record`)"""
    width = sinks[0].fmt.bytes
    count_done = 0
    while limit is None or count_done < limit:
        if seconds is not None and time.monotonic() - start >= seconds:
            break
        count = block if limit is None else min(block, limit - count_done)
        x, m = _read_block(sdr, chans, chans if multi else channel, count, timeout + count / rate)
        rows, metas = (x, m) if multi else ((x,), (m,))
        with _signals_held():
            for sink, part, row, meta in zip(sinks, parts, rows, metas):
                sink.write(row, meta=meta)
                part.samples, part.clipped, part.lost = sink.count, sink.clipped, sink.lost
                part.bytes = sink.count * width
            count_done = sinks[0].count
            if multi:
                out.samples = count_done
                _sum_parts(out, parts)
            out.elapsed = time.monotonic() - start
        done = [out.samples / limit] if limit else []
        done += [out.elapsed / seconds] if seconds else []
        out.fraction = min(max(done), 1.0) if done else None
        if progress is not None:
            if x.size:
                out.peak = float(np.abs(x.view(np.float32)).max())   # (|I| and |Q| in one pass)
            if progress(out) is True:
                break

def record(sdr, path, fmt=None, *, samples=None, seconds=None, size=None, gain=None, headroom_db=None,
           channel=0, timeout=5.0, sigmf=None, extra=None, description=None,
           progress=None, names=None, stop=None) -> Recording:
    """Record `channel` of an opened, configured device to `path`, until the first of `samples`, `seconds` or `size` (the
    sample file's, in bytes), or `progress` returns True, or `stop` (a `threading.Event`) is set, which ends it at the next block. At least one of those must be given.

    fmt: a `Formats` name (None: what the extension names, else cf32). Samples are scaled to it and saturate.
    sigmf: write the metadata beside the samples (None: unless the format can't have it; False: the samples alone), with
    the rate, frequency, retunes, lost samples and how the radio received: `capture` and `capture.sigmf` are SigMF
    recordings, `capture.cu8` keeps the samples there with `capture.cu8.sigmf-meta` beside them (see `FileSink`). extra: more SigMF global fields, and description: what the recording is, both as
    `FileSink`'s.
    gain: as `set_rx_gain` takes it: a fraction of the gain range, `units.dB(30)`, or "auto" (`find_gain(goal="snr")` on the
    signal there is now, below the most that doesn't clip less `headroom_db`; "auto-clip": that most, less `headroom_db`;
    `headroom_db` None: 6 dB where the signal comes and goes, as `find_gain`'s). None: the gain stays.
    timeout: seconds the radio may be late with samples.

    channel: one, or several (a sequence), received together into a file each: "cap.sigmf" becomes cap-ch0.sigmf,
    cap-ch1.sigmf..., each with its own lost samples; their samples line up. `size` is each file's. names: one text for each
    of several channels, in place of `ch0`, `ch1`: `names=("H", "V")` gives cap-H.sigmf and cap-V.sigmf.

    Starts receiving if the device wasn't, and stops it again. An exception (Ctrl-C too) ends the recording, with the
    file closed, and is raised. A KeyboardInterrupt has the `Recording` so far as its `recording`: Ctrl-C waits for the
    block being written, so that it counts what the files hold"""
    auto = _check_stop_and_gain(samples, seconds, size, progress, gain, headroom_db, stop)
    if stop is not None:   # (looked at as `progress` is, after each block)
        inner = progress
        progress = lambda r: stop.is_set() or (inner is not None and inner(r) is True)
    multi = not np.isscalar(channel)
    chans = tuple(channel) if multi else (channel,)
    if not chans or len(set(chans)) != len(chans):
        raise ValueError(f"channel is a channel, or several naming each once, not {channel!r}")
    if names is not None:
        if not multi:
            raise ValueError("names are for several channels: give channel a sequence")
        if isinstance(names, str) or len(names) != len(chans) or len(set(names)) != len(names) \
                or not all(isinstance(n, str) and n and not set(n) & set("/\\") for n in names):
            raise ValueError(f"names is one text for each of the {len(chans)} channels, each different and not a path, not {names!r}")
    names = [_channel_path(path, ch, None if names is None else names[i]) if multi else path for i, ch in enumerate(chans)]
    # (not opened yet: what is wrong with the arguments is said before the radio is touched or a file truncated)
    sinks = [FileSink(name, fmt, clip=True, sigmf=sigmf, hw=sdr.id, extra=extra,
                      description=description) for name in names]
    sigmf = sinks[0].sigmf
    _check_not_playing(sdr, names, sinks)
    limit = _sample_limit(sinks[0], samples, size)
    parts = [Recording(sink.path, sigmf, channel=ch) for sink, ch in zip(sinks, chans)]
    out = Recording(Path(path), sigmf, channels=tuple(parts)) if multi else parts[0]

    _apply_gain(sdr, gain, auto, chans, multi, headroom_db, timeout, parts)
    # (a server's device someone else controls: only they can start it, and `read` says so)
    started = not sdr.state["rx"] and sdr.is_controller
    if started:
        sdr.start_rx(channels=None if set(chans) <= set(sdr.rx_channels) else chans)
    opened = []
    done_well = False
    try:
        rate = sdr.get_rx_sample_rate(chans[0]) or 1e6
        if sigmf:
            _set_contexts(sdr, sinks, chans)
        # (at most 0.1 s at a time: `seconds` and `progress` are looked at often at a low rate too, and it fits the queue)
        block = min(settings.recording.CHUNK_SAMPLES, max(1, int(rate * 0.1)))
        start = time.monotonic()
        for sink in sinks:
            sink.open()
            opened.append(sink)
        _record_loop(sdr, sinks, parts, out, chans, channel, multi, limit, seconds, timeout, rate, block, start, progress)
        out.elapsed = time.monotonic() - start
        for part in parts:
            part.elapsed = out.elapsed
        done_well = True
    except KeyboardInterrupt as exc:
        for part in parts:
            part.elapsed = out.elapsed
        exc.recording = out
        raise
    finally:
        failed = _close_sinks(opened)   # (each, and the radio is stopped)
        if started and sdr.state["rx"]:
            sdr.stop_rx()
        if failed is not None and done_well:   # (else what ended the recording is the one raised)
            raise failed
    return out
