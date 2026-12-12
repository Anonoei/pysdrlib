"""Wrapper for processing files"""

from pathlib import Path


from .. import logger
from .. import err
from ..base import Formats, convert
from . import sigmf as _sigmf

# Decoded in C++, to the values `Formats.read` and `scale` give: the complex formats the stream converters know, but for
# cf64, which a File gives as complex128
_DECODED = frozenset(n for n in convert.NAMES if not n.startswith("cf64"))

class File:
    """Read samples from a file like a device: `File(path, fmt)`, then `read`, `forward`, `seek`...

    `fmt` names one of `pysdrlib.Formats` (e.g. `"cf32"`, `"ci8"`; see `pysdrlib.base.formats`). Samples are complex64 (or
    float32) with full scale at +-1, like a device's (see `Formats.scale`), with a SigMF recording's `pysdrlib:gain`
    (`FileSink(digital_gain=...)`) divided out. `scale=False` returns them as stored.
    Usable as a context manager, which opens and closes it:

        with File("capture.cfile", "cf32") as f:      # cf32: two float32 per sample
            for block in f.forward(8192, partial=True):
                ...

    A SigMF recording ("x.sigmf-meta", "x.sigmf-data", "x.sigmf", or just "x") needs no `fmt`: it comes from the metadata, with `rate`, `freq` and the rest in `meta`.
    So does a raw file with its metadata beside it ("x.cf32" and "x.cf32.sigmf-meta" naming it, as `FileSink` writes them).
    Nor does a file whose extension names its format (".cfile", ".cf32", ".cs16", ".cu8"...; see `Formats.from_extension`).
    At the end `read` returns what is left, then nothing (an empty array). Reading opens the file if it isn't open yet.

    A `File` can be pickled (to hand to a worker process) and copied. The new one has the same position and its own
    handle, and starts closed: it opens at its first read, which is where a missing file raises. A relative path is
    relative to the reader's working directory.
    """
    def __init__(self, path=None, fmt: str | None = None, scale: bool = True):
        self.log = logger.new("device.File")
        self.scale = scale   # return samples scaled to +-1, like a device (False: as stored)
        self.fmt: Formats = None # type: ignore
        self.path: Path = None # type: ignore
        self.meta: _sigmf.Meta | None = None   # a SigMF recording's metadata
        self.meta_path = None                  # ... its file
        self.count = 8192
        self.cur_samp = 0
        self.max_samp = 0
        self._fsize = 0
        self.f = None
        self._fmt_given = False   # `fmt` was given (it stays), not derived from a file (the next one has its own)
        if fmt is not None:
            self.set_fmt(fmt)
        if path is not None:
            self.set_path(path)
        if self.fmt is None and path is not None:
            raise err.UnknownFormat(f"{path}: give the sample format (fmt=...): its extension doesn't name one, and it isn't SigMF")

    @property
    def rate(self):
        """Sample rate of a SigMF recording (None: not recorded, or not SigMF)"""
        return self.meta.rate if self.meta else None
    @property
    def freq(self):
        """Centre frequency of the first sample of a SigMF recording (None: not recorded, or not SigMF)"""
        return self.meta.freq if self.meta else None

    @property
    def is_open(self) -> bool:
        """Whether the file is open (`open`, or the first read); `close` keeps the position for the next"""
        return self.f is not None

    def __getstate__(self):
        # The open handle and the logger don't pickle. The copy starts closed, so loading it can't fail on the file
        state = self.__dict__.copy()
        state["f"] = None
        del state["log"]
        return state
    def __setstate__(self, state):
        self.__dict__.update(state)
        self.log = logger.new("device.File")

    def __str__(self):
        return f"File ({self.cur_samp}/{self.max_samp},{self.fmt.name if self.fmt else None}): {self.path}"

    # Invariant while open: the file position is cur_samp * fmt.bytes
    def open(self):
        """Open the file for reading, at the current position"""
        self.log.trace("open()")
        if self.f is not None:
            self.log.warning("File is already open!")
        else:
            self.f = open(self.path, "rb")
            if self.fmt is not None:
                self._seek(self.cur_samp)
    def close(self):
        """Close the file; the position is kept"""
        self.log.trace("close()")
        if self.f is None:
            self.log.warning("File is already closed!")
        else:
            self.f.close()
            self.f = None

    def __enter__(self):
        self.open()
        return self
    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def get_samples(self):
        """The next `count` samples (see `set_sample_count`), as a device's `get_samples` would"""
        return self.read(self.count)

    # File specific interface
    def set_sample_count(self, count: int):
        """Samples returned by `get_samples` (default 8192)"""
        self.log.trace("set_sample_count(%s)", count)
        self.count = count

    def set_fmt(self, fmt: str):
        """Set the sample format by name (a `pysdrlib.Formats` member); the file length in samples follows"""
        self.log.trace("set_fmt(%s)", fmt)
        self.fmt = Formats.get(fmt)
        self._fmt_given = True
        if not self._fsize == 0:
            self.max_samp = self._fsize // self.fmt.bytes
    def get_fmt(self):
        """The sample format (a `pysdrlib.Formats` member)"""
        return self.fmt

    def set_path(self, path):
        """Set the file to read, from its first sample. Raises `FileNotFoundError` if it doesn't exist (the file read
        before then stays). A SigMF recording's metadata is read. The format is the one given (`fmt`, `set_fmt`) if one
        was; else this file's own, from its metadata or extension (None: neither says, so `set_fmt` it before reading).
        An open `File` stays open, on the new file"""
        self.log.trace("set_path(%s)", path)
        path = Path(path)
        data, meta_path = _sigmf.paths(path)
        meta = None
        if _sigmf.is_sigmf(path) or (not path.exists() and meta_path.is_file()):
            meta = _sigmf.read(meta_path)
            path = meta_path.with_name(meta.dataset) if meta.dataset else data
        elif (found := _sigmf.sidecar(path)) is not None:   # a raw file with its metadata beside it (`x.cf32.sigmf-meta`)
            meta_path, meta = found
        self.meta_path = meta_path if meta is not None else None
        fmt = self.fmt if self._fmt_given else (meta.fmt if meta is not None else Formats.from_extension(path))
        size = path.stat().st_size
        handle = path.open("rb") if self.f is not None else None
        if self.f is not None:
            self.f.close()
        self.f, self.path, self.meta, self.fmt, self._fsize = handle, path, meta, fmt, size
        self.cur_samp = 0
        self.max_samp = size // fmt.bytes if fmt is not None else 0
    def get_path(self):
        """The file being read (a `pathlib.Path`)"""
        return self.path

    def reset(self):
        """Go back to the first sample"""
        self.log.trace("reset()")
        self.cur_samp = 0
        if self.f is not None:
            self._seek(0)
    def seek(self, samp: int):
        """Move to sample index `samp`"""
        self.log.trace("seek(%s)", samp)
        if samp < 0 or samp > self.max_samp:
            raise err.Overflow(f"seek({samp}) outside 0..{self.max_samp}")
        self.cur_samp = samp
        if self.f is not None:
            self._seek(samp)
    def read(self, count: int, start: int | None = None):
        """The next `count` samples, from sample `start` if given, moving past them. At the end of the file, what is left
        (an empty array once there is none). A `start` outside the file raises `err.Overflow`"""
        self.log.trace("read(%s, start=%s)", count, start)
        self._ensure_open("read")
        self._need_fmt()
        if start is not None:
            self.seek(start)
        count = max(0, min(count, self.max_samp - self.cur_samp))
        samps = self._read(count)
        if len(samps) < count:
            raise err.Underflow(f"self._read({count}) at idx {self.cur_samp}, got {len(samps)}")
        self.cur_samp += count
        return samps
    def prev(self, count: int):
        """Move back <count> samples and return them (the samples just before the old position)"""
        self.log.trace("prev()")
        self._ensure_open("prev")
        self._need_fmt()
        if self.cur_samp - count < 0:
            raise err.Overflow(f"{self.cur_samp}-{count} < 0")
        self.cur_samp -= count
        self._seek(self.cur_samp)
        samps = self._read(count)
        self._seek(self.cur_samp)  # reading advanced the file; stay at cur_samp
        if len(samps) < count:
            raise err.Underflow(f"self._read({count}) at idx {self.cur_samp}, got {len(samps)}")
        return samps

    def _seek(self, samp: int):
        self.f.seek(samp * self.fmt.bytes) # type: ignore

    def _ensure_open(self, name):
        if self.f is None:
            if self.path is None:
                raise err.NotOpen(f"Cannot call `{name}` before a file is given (set_path)")
            self.open()

    def _need_fmt(self):
        if self.fmt is None:
            raise err.UnknownFormat(f"{self.path}: give the sample format (set_fmt): its extension doesn't name one, and it isn't SigMF")

    def _read(self, count: int):
        """Read <count> samples at the current position (does not touch cur_samp)"""
        if self.scale and self.fmt.name in _DECODED:
            samples = convert.sample_format(self.fmt).to_complex64(self.f.read(count * self.fmt.bytes))
        else:
            samples = self.fmt.read(self.f, count)
            if not self.scale:
                return samples
            samples = self.fmt.scale(samples)
        gain = self.meta.gain if self.meta is not None else None
        if gain is None:
            return samples
        if samples.dtype.kind != "c":
            return samples / samples.dtype.type(gain)
        parts = samples.view(samples.real.dtype)   # (what numpy's complex / real does, without the complex arithmetic)
        parts *= parts.dtype.type(1) / parts.dtype.type(gain)
        return samples

    def forward(self, count: int, partial: bool = False):
        """Yield blocks of <count> samples until EOF.

        With `partial=True`, a short final block is yielded too.
        """
        while self.cur_samp + count <= self.max_samp:
            yield self.read(count)
        if partial and self.cur_samp < self.max_samp:
            yield self.read(count)
    def reverse(self, count: int):
        """Yield blocks of `count` samples from the current position back toward the start, each one before the last"""
        while self.cur_samp - count >= 0:
            # return self.prev(count)
            yield self.prev(count)

    def percent(self, fraction: bool = True):
        """Return how much of the file has been read: 0.0-1.0 by default, 0-100 with `fraction=False`"""
        if self.max_samp == 0:
            return 0.0
        done = float(self.cur_samp/self.max_samp)
        return done if fraction else done * 100

    def __call__(self, count, partial: bool = False):
        return self.forward(count, partial)
