"""Write samples to a file in any of the Formats"""

import math
import time
from pathlib import Path

import numpy as np

from .. import logger
from .. import err as pysdr_err
from ..base import Formats
from ..base.io import RangeError
from . import sigmf as _sigmf

_EPOCH_PLAUSIBLE = 946684800.0   # 2000-01-01: a radio's clock later than this was set to a date, not counting from 0

# Global fields that say how the data file is read, or that FileSink writes from its own arguments
_SINK_FIELDS = {"core:" + name: why for names, why in (
    (("datatype", "sample_rate", "hw", "description"), "give FileSink's argument"),
    (("version", "recorder", "offset", "num_channels", "dataset", "metadata_only", "trailing_bytes", "sha512"),
     "pysdrlib's to say")) for name in names}

# `core:` fields that SigMF puts in captures or annotations
_ELSEWHERE = {"core:" + name: where for names, where in (
    (("frequency", "datetime", "global_index", "header_bytes"), "captures"),
    (("sample_start", "sample_count", "freq_lower_edge", "freq_upper_edge", "label", "comment"), "annotations"))
    for name in names}

def _global_field(key):
    """A global field the caller may set: one of their own, or a `core:` one FileSink doesn't write"""
    if key in _ELSEWHERE:
        raise ValueError(f"{key!r} isn't a global field: SigMF has it in {_ELSEWHERE[key]}")
    if key in _SINK_FIELDS:
        raise ValueError(f"{key!r} isn't for extra: {_SINK_FIELDS[key]}")
    if not (key.startswith("core:") and len(key) > len("core:")):
        _own_field(key)

def _own_field(key):
    """A metadata name of the caller's own"""
    namespace, colon, name = key.partition(":")
    if not (namespace and colon and name) or namespace in ("core", "pysdrlib"):
        raise ValueError(f"your own metadata is named namespace:name, not core: or pysdrlib:, so not {key!r}")

class FileSink:
    """Counterpart of File: `FileSink(path, fmt)`, then `write(samples)`. `fmt` left out: the one the extension names
    (".cs16" -> ci16...; see `Formats.from_extension`), else cf32.

    Truncates an existing file unless `append=True` (the format of an existing file is not checked). So opening a sink
    again after `close` starts the file over: `count`, `clipped`, the captures and the annotations start over with it.
    Samples written alone over a raw file remove pysdrlib's old metadata beside it.
    `open=True` opens it on construction.
    Samples are taken as a device gives them (full scale at +-1) and stored at the format's full scale, the inverse of
    `File`; `scale=False` stores them as given, in the format's own units. `clip=True` saturates values outside the format's range (and stores NaN as 0 in integer formats)
    instead of raising ValueError, and logs one warning
    ("N samples clipped") when the sink closes. `clipped` holds the running count. Usable as a context manager.

    The metadata is written beside the samples unless `sigmf=False` (`pysdrlib.file.sigmf.layout`): a path ending in
    ".sigmf" (or ".sigmf-data"/".sigmf-meta"), or with no extension, is a SigMF recording, the samples in
    `<name>.sigmf-data`; one with another extension keeps the samples there ("cap.cu8"), with "cap.cu8.sigmf-meta"
    naming it. Appending, or a format SigMF has no datatype for (4-bit, float16), writes the samples alone unless
    `sigmf=True` (which then raises). `path` is the samples' file, `meta_path` the metadata's (None: none).
    The metadata has the format, `rate`, `freq`, `hw` (a description
    of the radio) and `context` (how it received: `Device.get_rx_context()`, kept as `pysdrlib:rx`; its rate, frequency
    and radio fill in those not given). The meta file is written on open and kept up to date by `flush` and `close`. `write(samples, meta=m)`
    with a device's `RxMeta` fills in the rate and frequency, starts a new capture at each retune, and annotates where
    samples were lost, and dates the recording (`core:datetime`) by its first sample: the radio's clock where it holds a
    date, else when this machine received it (without one, when the sink opened); `retune(freq)` starts a capture by hand. Closing one that was given no rate logs a warning.

    `digital_gain=k` (with metadata only) multiplies the samples by `k` before they are stored, so a weak signal uses more of an integer
    format's range. It is saved as `pysdrlib:gain`, and `File` divides it out again. Samples that `k`
    takes past full scale are out of range (see `clip`).

    More SigMF metadata: `description="..."` says what the recording is (`core:description`). `extra` adds global
    fields: your own, named "namespace:name" (not `pysdrlib:`), and `core:` ones FileSink doesn't write itself
    (`core:author`, `core:license`, `core:geolocation`...). `annotate` marks a stretch of samples.
    """
    def __init__(self, path, fmt: str | None = None, append: bool = False, open: bool = False, clip: bool = False,
                 scale: bool = True, sigmf: bool | None = None, rate: float | None = None, freq: float | None = None, hw: str | None = None,
                 context=None, digital_gain: float | None = None, extra: dict | None = None,
                 description: str | None = None):
        self.log = logger.new("device.FileSink")
        self.fmt: Formats = Formats.get(fmt) if fmt is not None else (Formats.from_extension(path) or Formats.cf32)
        if sigmf is None:   # SigMF, unless it can't be (appending, a format SigMF has no name for) and wasn't asked for
            sigmf = _sigmf.is_sigmf(path) or (not append and self.fmt.sigmf is not None)
        self.sigmf = bool(sigmf)
        if self.sigmf and self.fmt.sigmf is None:
            raise ValueError(f"SigMF has no datatype for {self.fmt.name}: give sigmf=False for the samples alone")
        if self.sigmf and append:
            raise ValueError("appending to a SigMF recording is not supported: give sigmf=False")
        self.path, self.meta_path, self._dataset = _sigmf.layout(path, self.sigmf)
        if digital_gain is not None:
            if not (math.isfinite(digital_gain) and digital_gain > 0):
                raise ValueError(f"digital_gain is a factor above 0, not {digital_gain!r}")
            if not self.sigmf:
                raise ValueError("digital_gain needs a SigMF recording: only its metadata can say the samples were multiplied")
        self.digital_gain = None if digital_gain is None else float(digital_gain)
        if extra and not self.sigmf:
            raise ValueError("extra is SigMF metadata: this isn't a SigMF recording")
        self.extra = dict(extra or {})
        for key in self.extra:
            _global_field(key)
        if description is not None and not self.sigmf:
            raise ValueError("description is SigMF metadata: this isn't a SigMF recording")
        if description is not None and not isinstance(description, str):
            raise TypeError(f"description is text, not {description!r}")
        self.description = description
        self.append = append
        self.clip = clip
        self.scale = scale   # samples come with full scale at +-1, like a device's (see Formats.unscale)
        self._native = self.fmt.native if scale else None   # (see `write`)
        self.context = None   # how the radio received (RxContext), for SigMF
        self.rate = rate
        self._rate_from_meta = False  # `rate` came from an RxMeta, so it is this recording's alone
        self._opened = False
        self.hw = hw
        self.captures = [(0, freq)]   # (first sample, frequency) (SigMF)
        self._datetime = None
        self._start_over()
        self.f = None
        if context is not None:
            self.set_context(context)
        if open:
            self.open()

    def set_context(self, context):
        """How the radio received (`Device.get_rx_context()`), kept in SigMF metadata. Its rate, frequency and radio
        fill in those not given. Before anything is written"""
        self.context = context
        if self.rate is None:
            self.rate = context.rate
        if self.hw is None:
            self.hw = context.hw
        if len(self.captures) == 1 and self.captures[0][1] is None:
            self.captures = [(0, context.freq)]

    def annotate(self, comment=None, start=None, count=None, label=None, freq=None, **fields):
        """Mark samples in the SigMF metadata: from `start` (default: the next one written), `count` of them (None: not
        said). freq: (lower, upper) edges in Hz, on the air (not offsets from the centre). comment and label are
        `core:`'s; fields are your own, as {"myapp:snr": 12} given with `**`"""
        if not self.sigmf:
            raise ValueError("annotations are SigMF metadata: this isn't a SigMF recording")
        note = {"core:sample_start": int(self.count if start is None else start)}
        for key, value in (("core:sample_count", count), ("core:label", label), ("core:comment", comment)):
            if value is not None:
                note[key] = value
        if freq is not None:
            lower, upper = (float(f) for f in freq)
            if not (math.isfinite(lower) and math.isfinite(upper) and lower <= upper):
                raise ValueError(f"freq is (lower, upper) in Hz, not {freq!r}")
            note["core:freq_lower_edge"], note["core:freq_upper_edge"] = lower, upper
        for key, value in fields.items():
            _own_field(key)
            note[key] = value
        self.annotations.append(note)

    def __str__(self):
        return f"FileSink ({self.count},{self.fmt.name}): {self.path}"

    def open(self):
        """Open the file for writing (truncating it unless `append=True`)"""
        self.log.trace("open()")
        if self.f is not None:
            self.log.warning("File is already open!")
        else:
            self.f = open(self.path, "ab" if self.append else "wb")
            if self._opened and not self.append:
                self._start_over()
            self._opened = True
            try:
                if self.sigmf:
                    self._datetime = _sigmf.now()
                    self._write_meta()
                elif not self.append:
                    self._remove_stale_meta()
            except BaseException:
                self.f.close()
                self.f = None
                raise

    def _remove_stale_meta(self):
        """The metadata pysdrlib wrote beside the raw file now truncated: `File` would read the new samples by it"""
        found = _sigmf.sidecar(self.path)
        if found is not None and str(found[1].raw["global"].get("core:recorder", "")).startswith("pysdrlib"):
            self.log.info("removing %s: it described the samples that were in %s", found[0], self.path)
            found[0].unlink(missing_ok=True)

    def _start_over(self):
        """An empty file, new or truncated again: nothing said about what it held stands (the frequency now does)"""
        self.count = 0     # samples written through this sink
        self.clipped = 0   # samples that were saturated (clip=True only)
        self.lost = 0      # samples missing from the stream, as the RxMetas written say
        self.captures = [(0, self.freq)]   # (first sample, frequency) (SigMF)
        self.annotations = []
        self._last_index = None            # the stream index after the last RxMeta written
        self._unlocked = None              # the annotation of the stretch whose reference was not locked, while it goes on
        self._rate_warned = False
        if self._rate_from_meta:
            self.rate, self._rate_from_meta = None, False

    def close(self):
        """Close the file (writing the SigMF metadata), logging a warning if `clip=True` saturated any samples"""
        self.log.trace("close()")
        if self.f is None:
            self.log.warning("File is already closed!")
        else:
            f, self.f = self.f, None
            try:
                f.close()   # (writes what is buffered: a full disk fails here)
            finally:   # what was written before is described all the same
                if self.sigmf:
                    self._write_meta()
            if self.sigmf and self.rate is None:
                self.log.warning("%s has no sample rate: give FileSink rate= or context=, or write() the RxMeta (meta=)",
                                 self.path)
            if self.clipped:
                self.log.warning("%d samples clipped writing %s", self.clipped, self.path)

    def __enter__(self):
        if not self.is_open:   # (made with open=True, or opened by hand)
            self.open()
        return self
    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    @property
    def is_open(self) -> bool:
        """Whether the file is open (`open`, until `close`)"""
        return self.f is not None

    @property
    def freq(self):
        """The frequency of the samples being written now (SigMF: the last capture's)"""
        return self.captures[-1][1]

    def retune(self, freq):
        """The samples written from now on are at `freq` (a new SigMF capture)"""
        self._capture(self.count, freq)

    def _capture(self, start, freq):
        """The samples from `start` on (at or after the last capture's) are at `freq`: one capture per change"""
        if self.captures[-1][0] == start:
            self.captures[-1] = (start, freq)
            if len(self.captures) > 1 and self.captures[-2][1] == freq:
                self.captures.pop()
        elif freq != self.freq:
            self.captures.append((start, freq))

    def _note(self, meta):
        """What a device's RxMeta says about the block about to be written"""
        if self.count == 0 and meta.hw_time is not None and meta.hw_time > _EPOCH_PLAUSIBLE:
            self._datetime = _sigmf.iso(meta.hw_time)   # the radio's clock holds a date (GPS, set_time_now): it's exact
        elif self.count == 0 and meta.time is not None:   # when this machine received the first sample (not when opened)
            self._datetime = _sigmf.iso(time.time() - (time.monotonic() - meta.time))
        if self.rate is None:
            self.rate, self._rate_from_meta = meta.rate, True
        elif meta.rate != self.rate and self.sigmf and not self._rate_warned:
            self._rate_warned = True
            self.log.warning("the sample rate changed to %s while recording %s (SigMF has one rate)", meta.rate, self.path)
        if meta.freq is not None and meta.freq != self.freq:
            self.retune(meta.freq)
        if self._last_index is not None and meta.index > self._last_index:
            lost = meta.index - self._last_index   # between blocks: dropped, or skipped by a flush
            self.lost += lost
            self.annotations.append({"core:sample_start": self.count, "core:comment": f"{lost} samples missing before"})
        for offset, n in meta.gaps:
            if offset or self._last_index is None:
                self.lost += n
                self.annotations.append({"core:sample_start": self.count + offset, "core:comment": f"{n} samples lost before"})
        # (a gap inside the block moves the index on too: it isn't a jump before the next one. One at offset 0 is before
        # meta.index, already counted above)
        self._last_index = meta.index + meta.count + sum(n for offset, n in meta.gaps if offset)
        if meta.ref_locked is False and self._unlocked is None:
            self._unlocked = {"core:sample_start": self.count, "core:label": "unlocked",
                              "core:comment": "the reference clock was not locked"}
            self.annotations.append(self._unlocked)
        elif meta.ref_locked is True and self._unlocked is not None:
            self._unlocked["core:sample_count"] = self.count - self._unlocked["core:sample_start"]
            self._unlocked = None

    def missing(self, count):
        """Record that `count` samples are missing here, before what is written next: counted in `lost` and, in a SigMF
        recording, annotated. For a writer without the `RxMeta` that says so (`write(meta=)` does it from that)"""
        count = int(count)
        if count < 0:
            raise ValueError(f"missing() takes a count of samples, not {count}")
        if not count:
            return
        self.lost += count
        self.annotations.append({"core:sample_start": self.count, "core:comment": f"{count} samples missing before"})
        if self._last_index is not None:   # (a later `meta` that jumps over them doesn't count them again)
            self._last_index += count

    def _events(self, meta, base):
        for e in meta.events:
            if e.kind == "freq":
                self._capture(base + e.offset, e.value)

    def write(self, samples, meta=None):
        """Append samples (a 1-D array-like) in the sink's format.

        meta: the `RxMeta` a device's `read(..., meta=True)` returned with them: the rate, frequency, retunes and lost
        samples are recorded (in the SigMF metadata), and so is a stretch whose reference clock was not locked (`RxMeta.ref_locked` False, from the
        block where it was last seen locked or first seen not: a lock is asked every few seconds, so a shorter loss may not show).
        Values outside the format's range raise ValueError unless the sink was made with `clip=True`.
        """
        if self.f is None:
            raise pysdr_err.NotOpen("Cannot call `write` when file isn't open")
        arr = np.asarray(samples)
        if arr.ndim != 1:
            raise ValueError(f"write() takes 1-D samples, got shape {arr.shape}; flatten or write per channel")
        if self.digital_gain is not None:
            double = self.fmt.value.wide()
            if arr.dtype.kind == "c":
                kind = np.complex128 if double else np.complex64
            else:
                kind = np.float64 if double else np.float32
            arr = arr.astype(kind, copy=False)
            # (stored units of an unsigned format are about its middle, which stays where it is)
            offset = 0 if self.scale else self.fmt.value.offset()
            if offset:
                middle = kind(offset * (1 + 1j) if arr.dtype.kind == "c" else offset)
                arr = (arr - middle) * kind(self.digital_gain) + middle
            else:
                arr = arr * kind(self.digital_gain)
        native = self._native
        if native is not None and arr.dtype == np.complex64 and not native.outside(arr):
            # a device's samples, all in range (as nearly always): encoded in C++ in one pass, as the radio's own are
            self.f.write(native.from_complex64(arr))
            return self._wrote(len(arr), 0, meta)
        if self.scale:
            arr = self.fmt.unscale(arr)
        nclipped = 0
        if self.clip:
            arr, nclipped = self._clip(arr)
        try:
            self.fmt.write(self.f, arr)
        except RangeError as e:
            raise RangeError(f"{e} (FileSink(clip=True) saturates instead)") from e
        self._wrote(len(arr), nclipped, meta)

    def _wrote(self, count, nclipped, meta):
        """Count what was written (only after the write succeeded, so a failed one leaves the counters alone)"""
        if meta is not None:
            self._note(meta)
            self._events(meta, self.count)
        self.count += count
        self.clipped += nclipped

    def _clip(self, arr):
        limits = self.fmt.limits()
        if limits is None or arr.size == 0:
            return arr, 0
        lo, hi = limits
        if self.fmt.value.wide() and arr.dtype.kind in "fc":   # in float32, one past the top would pass as the top
            arr = arr.astype(np.complex128 if arr.dtype.kind == "c" else np.float64, copy=False)
        is_complex = arr.dtype.kind == "c"
        # clip I and Q separately, in the array's own precision
        parts = np.ascontiguousarray(arr).view(arr.real.dtype) if is_complex else arr
        bad = (parts < lo) | (parts > hi)
        if parts.dtype.kind == "f" and self.fmt.integer:
            nan = np.isnan(parts)  # NaN has no integer value: store 0 and count it (inf saturates)
            if nan.any():
                parts = np.where(nan, 0, parts).astype(parts.dtype, copy=False)
                bad |= nan
        if not bad.any():   # (the usual case, and far cheaper than counting samples)
            return arr, 0
        if is_complex:
            bad = bad.reshape(-1, 2).any(axis=1)
        nbad = int(bad.sum())
        out = np.clip(parts, lo, hi)
        return (out.view(arr.dtype) if is_complex else out), nbad

    def flush(self):
        """Write buffered samples to disk (and the SigMF metadata so far)"""
        if self.f is not None:
            self.f.flush()
            if self.sigmf:
                self._write_meta()

    def _write_meta(self):
        captures = [c for k, c in enumerate(self.captures) if k == 0 or c[0] < max(self.count, 1)]
        extra = {**self.extra, **({"core:hw": self.hw} if self.hw else {})}
        if self.description is not None:
            extra["core:description"] = self.description
        if self._unlocked is not None:   # (still unlocked at the end: through the last sample)
            self._unlocked["core:sample_count"] = self.count - self._unlocked["core:sample_start"]
        annotations = sorted(self.annotations, key=lambda a: a["core:sample_start"])   # (as SigMF wants them)
        _sigmf.write(self.path, self.fmt, self.rate, captures, self._datetime, annotations, extra, self.context, self.digital_gain,
                     meta_path=self.meta_path, dataset=self._dataset)

