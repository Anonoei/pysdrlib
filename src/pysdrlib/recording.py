"""Record a radio to a file: `pysdrlib.record`, what `pysdrlib record` runs

    with pysdrlib.open("sim") as sdr:
        sdr.initialize(cf=433.92e6, Fs=2e6)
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
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np

from .file.replay import _check_not_the_recording
from .file.sigmf import is_sigmf
from .file.sink import FileSink
from .base.formats import Formats

__all__ = ["record", "Recording"]

CHUNK_SAMPLES = 65536

def _gain_timeout(sdr, channel, timeout):
    """What each of `find_gain`'s reads may take: its longest (4 blocks) at the sample rate, and `timeout` more"""
    return timeout + 4 * CHUNK_SAMPLES / (sdr.get_rx_sample_rate(channel) or 1e6)

@dataclass
class Recording:
    """How far a recording is (`progress`), and what it came to (`record`'s return). One object, updated as it goes.

    path: the sample file; samples, bytes: what is in it; elapsed: seconds; fraction: 0 to 1 of the nearest stop (None:
    there is none); peak: the largest |I| or |Q| of the newest block, full scale 1 (None without `progress`); clipped:
    samples saturated in the file; lost: samples missing from the stream; gain: the fraction `gain="auto"` set"""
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

def record(sdr, path, fmt=None, *, samples=None, seconds=None, size=None, gain=None, gain_db=None, headroom_db=0.0,
           channel=0, timeout=5.0, sigmf=None, extra=None, progress=None) -> Recording:
    """Record `channel` of an opened, configured device to `path`, until the first of `samples`, `seconds` or `size` (the
    sample file's, in bytes), or `progress` returns True. At least one of those four must be given.

    fmt: a `Formats` name (None: what the extension names, else cf32). Samples are scaled to it and saturate.
    sigmf: write SigMF (None: when the name says so), with the rate, frequency, retunes, lost samples and how the radio
    received. extra: your own SigMF global fields, as `FileSink`'s.
    gain: a fraction of the gain range, or "auto": `find_gain` on the signal there is now, less `headroom_db`. gain_db:
    decibels instead. Neither: the gain stays.
    timeout: seconds the radio may be late with samples.

    Starts receiving if the device wasn't, and stops it again. An exception (Ctrl-C too) ends the recording, with the
    file closed, and is raised"""
    if samples is None and seconds is None and size is None and progress is None:
        raise ValueError("give a stop: samples, seconds, size, or a progress that returns True")
    if gain is not None and gain_db is not None:
        raise ValueError("give gain (a fraction, or 'auto') or gain_db, not both")
    if headroom_db and gain != "auto":
        raise ValueError("headroom_db goes with gain='auto'")
    sigmf = is_sigmf(path) if sigmf is None else bool(sigmf)
    playing = getattr(sdr, "file", None)   # (the `file` driver: the recording it plays)
    if playing is not None:
        _check_not_the_recording(playing, path, name="path", doing="recording")
    # (not opened yet: what is wrong with the arguments is said before the radio is touched or a file truncated)
    sink = FileSink(path, fmt, clip=True, scale=True, sigmf=sigmf, hw=getattr(sdr, "id", None), extra=extra)
    limit = samples
    if size is not None:
        if size < sink.fmt.bytes:
            raise ValueError(f"size {size} bytes holds no {sink.fmt.name} sample ({sink.fmt.bytes} bytes)")
        limit = int(size // sink.fmt.bytes) if limit is None else min(limit, int(size // sink.fmt.bytes))
    out = Recording(sink.path, sigmf)

    if gain == "auto":
        out.gain = sdr.find_gain(channel=channel, headroom_db=headroom_db, timeout=_gain_timeout(sdr, channel, timeout))
    elif gain is not None:   # (flush: what a running stream has queued was received at the old gain)
        sdr.set_rx_gain(gain, channel=channel, flush=True)
    elif gain_db is not None:
        sdr.set_rx_gain_db(gain_db, channel=channel, flush=True)
    # (a server's device someone else controls: only they can start it, and `read` says so)
    started = not sdr.state["rx"] and getattr(sdr, "is_controller", True)
    if started:
        sdr.start_rx(channels=None if channel in sdr.rx_channels else (channel,))
    try:
        rate = sdr.get_rx_sample_rate(channel) or 1e6
        if sigmf:   # (the chain, reference and gains: only SigMF keeps them)
            sink.set_context(sdr.get_rx_context(channel))
        following = None   # the stream index the next block should start at
        start = time.monotonic()
        with sink:
            while limit is None or out.samples < limit:
                if seconds is not None and time.monotonic() - start >= seconds:
                    break
                count = CHUNK_SAMPLES if limit is None else min(CHUNK_SAMPLES, limit - out.samples)
                x, m = sdr.read(count, timeout=timeout + count / rate, meta=True, channel=channel)
                sink.write(x, meta=m)
                inside = sum(n for at, n in m.gaps if at)   # (a gap at 0 is before m.index: part of the jump)
                out.lost += inside + (sum(n for at, n in m.gaps if not at) if following is None
                                      else max(0, m.index - following))
                following = m.index + m.count + inside
                out.samples, out.clipped = sink.count, sink.clipped
                out.bytes = sink.count * sink.fmt.bytes
                out.elapsed = time.monotonic() - start
                done = [out.samples / limit] if limit else []
                done += [out.elapsed / seconds] if seconds else []
                out.fraction = min(max(done), 1.0) if done else None
                if progress is not None:
                    if len(x):
                        out.peak = max(float(np.abs(x.real).max()), float(np.abs(x.imag).max()))
                    if progress(out) is True:
                        break
        out.elapsed = time.monotonic() - start
    finally:
        if started and sdr.state["rx"]:
            sdr.stop_rx()
    return out
