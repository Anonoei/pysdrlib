"""SigMF recordings (https://sigmf.org): samples in `<name>.sigmf-data`, what they are in `<name>.sigmf-meta` (JSON)

A raw file with another name can have its metadata too: `cap.cf32.sigmf-meta` beside `cap.cf32`, naming it in
`core:dataset` (`layout`, `sidecar`). `FileSink` writes one for any name unless told not to, and `File` reads it.

pysdrlib reads and writes the core namespace: the datatype, sample rate, the captures (the centre frequency from each
sample on, and when the recording started), and annotations (pysdrlib marks samples lost while recording with one).
How the radio received is its own extension, `pysdrlib:rx` in the global object (an `RxContext`: the chain between the
radio and the air with its LO and whether it inverts the spectrum, the reference correction and clock source, gains,
antenna port), declared in `core:extensions` as optional: other readers skip it, `Meta.context` gives it back.
`pysdrlib:gain` is the factor the stored samples were multiplied by (`FileSink(digital_gain=...)`), given back as `Meta.gain`.
Sample numbers are counted from the first sample of the data file: `core:offset` (a recording split over files) is
taken off the captures' and annotations' `core:sample_start`, in `Meta` (`Meta.raw` is the file as it is). When the
first capture has no `core:datetime` but a later one does, the first sample's time is worked back from it at the sample
rate.
Only single-channel, little-endian recordings in a datatype `Formats` has (see `Formats.sigmf`).
"""
import datetime as _dt
import json
import os
from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .. import err as _err
from ..base import Formats
from ..base.io import retry_busy

VERSION = "1.2.0"
EXTENSION, EXTENSION_VERSION = "pysdrlib", "1.4.0" # Our namespace in a recording's global object (`pysdrlib:rx`);
                                                   # 1.1.0: ppm_accuracy, the chain's lo_accuracy; 1.2.0: level_offset,
                                                   # level_accuracy, the chain's channel and polarization; 1.4.0: the chain's gain_db, pointing, notes;
                                                   # 1.3.0: pysdrlib:gain
_SUFFIXES = (".sigmf-data", ".sigmf-meta", ".sigmf")

def is_sigmf(path) -> bool:
    """`path` names a SigMF recording: one of its files (".sigmf-data", ".sigmf-meta"), or ".sigmf" for both"""
    return Path(path).suffix in _SUFFIXES

def paths(path):
    """(data path, meta path) of the recording `path` names (any of its files, ".sigmf", or the name without a suffix)"""
    p = Path(path)
    base = p.with_suffix("") if p.suffix in _SUFFIXES else p
    return base.with_name(base.name + ".sigmf-data"), base.with_name(base.name + ".sigmf-meta")

def layout(path, sigmf=True):
    """Where a recording written to `path` goes: (data path, meta path or None, dataset or None). A SigMF name
    (".sigmf", ".sigmf-data", ".sigmf-meta") or one with no extension is a SigMF recording: `name.sigmf-data` and
    `name.sigmf-meta`. Another extension (".cf32", ".cu8", ".bin") keeps the samples at `path`, with `name.sigmf-meta`
    beside them naming it as its `core:dataset` (SigMF's non-conforming dataset): the file other programs expect, and
    the metadata too. sigmf=False: the samples at `path` alone"""
    p = Path(path)
    if not sigmf:
        return p, None, None
    if p.suffix in _SUFFIXES or not p.suffix:
        data, meta = paths(p)
        return data, meta, None
    return p, p.with_name(p.name + ".sigmf-meta"), p.name

def sidecar(path):
    """The metadata of the raw file `path` (as `layout` writes it): its `.sigmf-meta` when that names `path` as its
    dataset, else None. (meta path, Meta)"""
    p = Path(path)
    meta_path = p.with_name(p.name + ".sigmf-meta")
    if p.suffix in _SUFFIXES or not meta_path.is_file():
        return None
    try:
        meta = read(meta_path)
    except (ValueError, OSError):
        return None
    return (meta_path, meta) if meta.dataset == p.name else None

def iso(seconds):
    """Seconds since the epoch, as SigMF writes a time (ISO 8601, UTC)"""
    return _dt.datetime.fromtimestamp(seconds, _dt.timezone.utc).isoformat().replace("+00:00", "Z")

def now():
    """The current time, as SigMF writes it"""
    return iso(_dt.datetime.now(_dt.timezone.utc).timestamp())

@dataclass
class Meta:
    """What a `.sigmf-meta` says, as pysdrlib uses it. captures: [(first sample, frequency or None)], in order;
    datetime: when the first sample was taken. Sample numbers (captures, annotations) count from the data file's first;
    raw: the whole JSON, as it is, for any other field"""
    fmt: Formats
    rate: Optional[float] = None
    captures: list = field(default_factory=list)
    datetime: Optional[str] = None
    annotations: list = field(default_factory=list)
    raw: dict = field(default_factory=dict)

    @property
    def start_time(self):
        """When the first sample was taken, in seconds since the epoch (from `datetime`; None if not recorded)"""
        if not self.datetime:
            return None
        try:
            return _dt.datetime.fromisoformat(self.datetime.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None

    @property
    def gain(self):
        """The factor the stored samples were multiplied by (`pysdrlib:gain`; None: as received). Raises ValueError for
        one that isn't a number above 0"""
        value = self.raw.get("global", {}).get(EXTENSION + ":gain")
        if value is None:
            return None
        if not (isinstance(value, (int, float)) and 0 < value < float("inf")):
            raise ValueError(f"{EXTENSION}:gain is a number above 0, not {value!r}")
        return float(value)

    @property
    def dataset(self):
        """The data file's name where it isn't `name.sigmf-data` (`core:dataset`; None: it is)"""
        return self.raw.get("global", {}).get("core:dataset")

    @property
    def description(self):
        """What the recording is (`core:description`; None: not said)"""
        return self.raw.get("global", {}).get("core:description")

    @property
    def context(self):
        """How the radio received (`RxContext`), when the recording says (`pysdrlib:rx`); None otherwise"""
        obj = self.raw.get("global", {}).get(EXTENSION + ":rx")
        if obj is None:
            return None
        from ..base.stream import RxContext
        return RxContext.from_json(obj)

    @property
    def freq(self):
        """Centre frequency of the first sample (None: not recorded)"""
        return self.captures[0][1] if self.captures else None

    def freq_at(self, sample):
        """Centre frequency at `sample`: the one of the last capture that starts at or before it (and says one)"""
        for k in range(bisect_right(self.captures, sample, key=lambda c: c[0]) - 1, -1, -1):
            if self.captures[k][1] is not None:
                return self.captures[k][1]
        return self.freq

def read(path) -> Meta:
    """The metadata of the recording `path` names. Raises ValueError for one pysdrlib can't read"""
    _, meta_path = paths(path)
    with retry_busy(open, meta_path, encoding="utf-8") as f:
        raw = json.load(f)
    glob = raw.get("global", {}) if isinstance(raw, dict) else None
    if not isinstance(glob, dict):
        raise ValueError(f"{meta_path}: not SigMF metadata (an object with a \"global\" object)")
    datatype = glob.get("core:datatype")
    try:
        fmt = Formats.get(datatype)
    except KeyError as e:
        raise _err.UnknownFormat(f"{meta_path}: datatype {datatype!r} is not supported: {e}") from None
    channels = _whole(glob.get("core:num_channels", 1), meta_path, "core:num_channels")
    if channels != 1:
        raise ValueError(f"{meta_path}: {channels} channels; only single-channel recordings are supported")
    raw_caps = _list_of_objects(raw.get("captures", []), meta_path, "captures")
    caps = sorted(raw_caps, key=lambda c: _whole(c.get("core:sample_start", 0), meta_path, "captures core:sample_start"))
    offset = _whole(glob.get("core:offset", 0) or 0, meta_path, "core:offset")
    starts = [_whole(c.get("core:sample_start", 0), meta_path, "captures core:sample_start") - offset for c in caps]
    for c in caps:
        if c.get("core:frequency") is not None:
            _number(c["core:frequency"], meta_path, "captures core:frequency")
    captures = [(max(0, start), c.get("core:frequency")) for k, (start, c) in enumerate(zip(starts, caps))
                if not (k + 1 < len(starts) and start < 0 and starts[k + 1] <= 0)]   # (superseded before the file starts)
    rate = glob.get("core:sample_rate")
    if rate is not None:
        rate = _number(rate, meta_path, "core:sample_rate")   # (a rate of 0 or below is kept: `pysdrlib play --rate` replaces it)
    when = next(((start, c["core:datetime"]) for start, c in zip(starts, caps) if "core:datetime" in c), None)
    if when is not None:
        when = _first_sample_time(*when, rate)
    annotations = _list_of_objects(raw.get("annotations", []), meta_path, "annotations")
    for a in annotations:
        _whole(a.get("core:sample_start", 0), meta_path, "annotations core:sample_start")
        if a.get("core:sample_count") is not None:
            _whole(a["core:sample_count"], meta_path, "annotations core:sample_count")
    if offset:
        annotations = [a for a in (_shifted(a, offset) for a in annotations) if a is not None]
    return Meta(fmt, rate, captures, when, annotations, raw)

_LIMIT = 2 ** 62   # (a sample number beyond this is not a position in any file)

def _number(value, meta_path, what):
    """`value` as a finite float; ValueError naming the file and field if it is not a number"""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not -_LIMIT < value < _LIMIT:
        raise ValueError(f"{meta_path}: {what} is {value!r}; it is a finite number")
    return float(value)

def _whole(value, meta_path, what):
    """`value` as an int (a whole number); ValueError naming the file and field if it is not one"""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not -_LIMIT < value < _LIMIT:
        raise ValueError(f"{meta_path}: {what} is {value!r}; it is a whole number")
    return value

def _list_of_objects(value, meta_path, what):
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise ValueError(f"{meta_path}: {what} is a list of objects")
    return value

def _first_sample_time(start, text, rate):
    """When sample 0 was taken, from `text`, the time of sample `start` (None: can't be worked out)"""
    if start == 0:
        return text   # as written
    taken = Meta(None, datetime=text).start_time
    if taken is None or not rate:
        return None
    return iso(taken - start / rate)

def _shifted(annotation, offset):
    """The annotation with its samples counted from the data file's first, cut to what is in the file; None if none is"""
    start = int(annotation.get("core:sample_start", 0)) - offset
    out = {**annotation, "core:sample_start": max(0, start)}
    count = annotation.get("core:sample_count")
    if start < 0:
        if count is None or start + count <= 0:
            return None
        out["core:sample_count"] = start + count
    return out

def _plain(obj):
    """json.dump default: a numpy scalar (a gain, a frequency) as the Python number it holds"""
    item = getattr(obj, "item", None)
    if callable(item) and getattr(obj, "shape", None) == ():
        return item()
    raise TypeError(f"{type(obj).__name__} is not JSON serializable")

def write(path, fmt, rate=None, captures=(), datetime=None, annotations=(), extra=None, context=None, gain=None,
          meta_path=None, dataset=None):
    """Write the `.sigmf-meta` of the recording `path` names (or `meta_path`). captures: [(first sample, frequency)];
    extra: more global fields ({"core:hw": ...}); context: how the radio received (an `RxContext`, stored as
    `pysdrlib:rx`); gain: the factor the samples were multiplied by (`pysdrlib:gain`); dataset: the data file's name,
    where it isn't `name.sigmf-data` (`core:dataset`, see `layout`). Written to a temporary file and renamed, so a
    reader never sees half of it"""
    fmt = Formats.get(fmt)
    if fmt.sigmf is None:
        raise ValueError(f"SigMF has no datatype for {fmt.name}: use one of "
                         f"{', '.join(f.name for f in Formats if f.sigmf)}")
    meta_path = paths(path)[1] if meta_path is None else Path(meta_path)
    from .. import __version__
    glob = {"core:datatype": fmt.sigmf, "core:version": VERSION, "core:recorder": f"pysdrlib {__version__}"}
    if dataset is not None:
        glob["core:dataset"] = str(dataset)
    if rate is not None:
        glob["core:sample_rate"] = float(rate)
    glob.update(extra or {})
    if context is not None or gain is not None:
        glob["core:extensions"] = [*(e for e in glob.get("core:extensions", []) if e.get("name") != EXTENSION),
                                   {"name": EXTENSION, "version": EXTENSION_VERSION, "optional": True}]
    if context is not None:
        glob[EXTENSION + ":rx"] = context.json()
    if gain is not None:
        glob[EXTENSION + ":gain"] = float(gain)
    caps = []
    for k, (start, freq) in enumerate(captures or [(0, None)]):
        c = {"core:sample_start": int(start)}
        if freq is not None:
            c["core:frequency"] = float(freq)
        if k == 0 and datetime is not None:
            c["core:datetime"] = datetime
        caps.append(c)
    doc = {"global": glob, "captures": caps, "annotations": list(annotations)}
    tmp = meta_path.with_name(meta_path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, default=_plain)
        retry_busy(os.replace, tmp, meta_path)   # (not Path.replace: 3.10 binds os.replace at import, out of a test's reach)
    except BaseException:   # (a full disk: no half-written file left behind)
        tmp.unlink(missing_ok=True)
        raise
