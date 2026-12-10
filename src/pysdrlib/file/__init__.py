"""Sample files: read them like a device, write them from one, play a recording back as a radio.

Both directions use the formats in `pysdrlib.Formats` (`pysdrlib.Formats.ls()` lists them; reference: `pysdrlib.base.formats`).
The walkthrough, with code, is the *Sample files* guide.

| Class | |
| --- | --- |
| `File(path, fmt)` | Reads samples from a file, forward or back, in blocks |
| `FileSink(path, fmt)` | Writes samples to a file |
| `PreRoll(seconds)` | Holds the last seconds of a stream, to write when something happens (`pysdrlib.file.preroll`) |
| `pysdrlib.open("file", path=..., tx_path=...)` | Plays a recording back as a receiving device, and/or records what it transmits (`Replay`) |

Any of them can be a [SigMF](https://sigmf.org) recording: `name.sigmf-data` with `name.sigmf-meta` beside it.

Format names follow SigMF: the number is the bits of one value (I or Q), so a GNU Radio `.cfile` (two float32) is
`cf32`, an RTL-SDR `.cu8` is `cu8`, and `ci16` is two int16. Before pysdrlib 0.5 the number was the bits of the whole
sample (`cf64` was two float32): check old code.

`File` has `get_samples()`, so code that processes a device's samples can be pointed at a recording (for the whole
`Device` interface, replay it). Both scale: samples are as a device's, full scale at +-1, whatever the format stores
(`scale=False`: as stored, in the format's own units).

## Reading

| Call | |
| --- | --- |
| `read(count, start=None)` | The next `count` samples (from sample `start`). At the end, what is left, then an empty array |
| `forward(count, partial=False)` | Yield blocks until EOF. `File(...)(count)` is the same |
| `prev(count)`, `reverse(count)` | Step back, returning the samples just passed (`reverse` yields block after block to the start) |
| `seek(sample)`, `reset()` | Move to a sample index / the start. `seek` outside the file raises `err.Overflow` |
| `percent(fraction=True)` | How much of the file has been read |
| `get_samples()` | `read(count)` with `count` from `set_sample_count` (default 8192) |

Positions and lengths are in **samples**, not bytes (`f.cur_samp`, `f.max_samp`). A trailing partial sample in the
file is ignored.

## Writing

- `FileSink(path, fmt, append=False, open=False, clip=False)` truncates an existing file unless `append=True`. The format
  of an existing file is **not** checked when appending.
- Opening a sink again after closing it starts the file over (`count`, captures and annotations too), unless
  `append=True`.
- `write()` takes 1-D samples (other shapes raise `ValueError`: flatten, or write each channel to its own file) and needs
  the sink open (`open()`, `open=True` or `with`).
- A value outside the format's range (including NaN or infinity in an integer format) raises `ValueError`; nothing
  wraps. With `clip=True` values saturate instead (each I/Q component on its own), NaN is stored as 0, and one warning,
  "N samples clipped", is logged when the sink closes. `FileSink.clipped` holds the running count.

## SigMF

- `FileSink` writes the metadata unless `sigmf=False`: a path ending in `.sigmf` (or `.sigmf-data`/`.sigmf-meta`), or
  with no extension, is a SigMF recording; one with another extension keeps the samples there ("cap.cu8"), with
  "cap.cu8.sigmf-meta" naming it (`sigmf.layout`), which `File` reads too. The `.sigmf-meta` file is written when the
  sink opens, and brought up to date by `flush()` and `close()`.
- `write(x, meta=m)` with the `RxMeta` of `sdr.read(..., meta=True)` records the stream as the device saw it: the
  sample rate and frequency (when not given), a capture at every retune, and an annotation wherever samples were lost or
  skipped by a flush.
- From a radio whose clock holds a date (UHD set from GPS or `set_time_now`, a replay), `core:datetime` is the radio's
  time of the first sample (`RxMeta.hw_time`), not the computer's when the file was opened.
- `File` takes the format from the metadata (a `fmt` given wins), and has `rate`, `freq` and `meta` (a `sigmf.Meta`).
- Datatypes: every format with a SigMF name (`Formats.cf32.sigmf == "cf32_le"`; `Formats.get("cu8")` works too).
  Not supported: big-endian, multi-channel recordings, and formats SigMF has no name for (4-bit, one's complement,
  float16). Appending to a SigMF recording isn't supported.
- `FileSink(..., digital_gain=k)` multiplies the samples by `k` before storing them, for a weak signal in an integer format. It
  is saved as `pysdrlib:gain`; `File` and replay divide it out, `File(..., scale=False)` and other SigMF
  readers see the multiplied values.
- A recording closed without a sample rate (none given, no `meta=`) logs a warning.
- Reading, sample numbers count from the data file's first sample (`core:offset` is taken off), and `meta.datetime` is
  that sample's time.

## Replay

- Samples are delivered in blocks on a thread, paced to the sample rate; `realtime=False` delivers them as fast as they
  are read (nothing is dropped: playback waits for the reader).
- The frequency follows the recording: each SigMF capture is a retune, an `Event` in `RxMeta`. `set_rx_freq` only
  relabels the stream, and the sample rate is fixed at the recording's.
- At the end it starts again with `loop=True`; otherwise delivery stops, `sdr.eof` is True, and `read` times out.
- A recording that can't be read while it plays (cut short, a disk error) ends the stream: `read` raises `err.Lost`.
- `sdr.seek(sample)`, `sdr.position` and `sdr.length` move around the recording.
- `RxMeta.hw_time` is when the recording took each sample (from the SigMF `core:datetime`), across loops and seeks.
- A server hosts it like any radio: `pysdrlib.device("remote", address, "file").open(path=..., loop=True)`, or
  `pysdrlib server --open file:path=cap.sigmf,loop=true`.

## Transmitting to a file

- What is written goes to `tx_path` in `tx_format` (default `cf32`; SigMF for a `.sigmf` name), scaled to the format's
  full scale and saturated there.
- With `realtime` (the default) it goes out at the transmit rate like a radio's: `write` blocks while more than
  `TX_BUFFER_SECONDS` is queued ahead of the clock, and `get_tx_stats()` counts `sent`, `pending` and `underruns` (a
  write that came after everything had gone out). `realtime=False` takes it as fast as it is written.
- `tx_path` can't be the recording being played (`ValueError`).
- With `path` too, it plays a recording and records what is transmitted at once (a loopback for testing); without, it
  only transmits.

## Errors

`pysdrlib.err` defines `Overflow` (asking for samples past either end of the file) and `Underflow` (the file had
fewer samples than its size promised, e.g. it was truncated while being read). Using a `File` or `FileSink` that is not
open raises `err.NotOpen`.

Tests are in `tests/unit/file/test_file.py`.
"""
from typing import TYPE_CHECKING

from . import sigmf
from .file import File
from .sink import FileSink
from .preroll import PreRoll

if TYPE_CHECKING:
    from .replay import Replay
    Device = Replay
    find = Replay.find

def __getattr__(name):
    """`Replay`, `Device` and `find`, when first used: a replayed recording is a radio, and needs the device stack"""
    if name not in ("Replay", "Device", "find"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from .replay import Replay
    # pysdrlib.open("file", path=...): a recording played back like a radio; nothing to list, so open it with a path
    globals().update(Replay=Replay, Device=Replay, find=Replay.find)
    return globals()[name]
