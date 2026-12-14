# Sample files

`File` reads a sample file, `FileSink` writes one, and the `file` driver plays a recording back as a radio (and
records what is transmitted to it). The formats are `pysdrlib.Formats` (`Formats.ls()` lists them). Their names
follow SigMF: the number is the bits of one value (I or Q). So a GNU Radio `.cfile` is `cf32`, an RTL-SDR `.cu8` is
`cu8`, and `ci16` is two int16. The semantics of every call are on the [`pysdrlib.file`](../api/file.md) page.

## Raw files

```python
--8<-- "examples/files.py:raw"
```

Neither class scales: integer formats are read and written as stored. A value outside an integer format's range
raises `ValueError` unless the sink was made with `clip=True`.

## SigMF

`FileSink` writes the metadata beside the samples unless told not to (`sigmf=False`), as [SigMF](https://sigmf.org):

| Path | Samples | Metadata |
| --- | --- | --- |
| `cap`, `cap.sigmf` | `cap.sigmf-data` | `cap.sigmf-meta` |
| `cap.cu8` (any other extension) | `cap.cu8`, as other programs expect it | `cap.cu8.sigmf-meta`, naming `cap.cu8` as its `core:dataset` |

`File` reads the metadata back either way (`File("cap.cu8")` has its rate and frequency). A format SigMF has no
datatype for (4-bit, one's complement, float16), and appending, write the samples alone.
Giving `write` the `RxMeta` of each block records the stream as the radio saw it:

```python
--8<-- "examples/files.py:sigmf"
```

`FileSink(..., context=sdr.get_rx_context())` also keeps how the radio received: the LNB or converter in front of it
(its LO, and whether the spectrum arrives mirrored), the reference correction and clock, gains and antenna port. It is
stored as `pysdrlib:rx`, an optional SigMF extension that other readers skip. `sigmf.read(path).context` or
`File(path).meta.context` gives it back, a replayed recording reports it, and `pysdrlib play --info` prints it.

## A recording as a radio

```python
--8<-- "examples/files.py:replay"
```

The recording is delivered on a thread, paced to its sample rate (`realtime=False`: as fast as it is read), and each
SigMF capture is a retune. Retuning it changes only the frequency reported, not the samples. A server hosts it like a radio:
`pysdrlib server --open file:path=capture.sigmf,loop=true`.

A recording plays faster or slower than it was made with `speed=`: `pysdrlib.open("file", path="cap.sigmf", speed=4)` delivers
it four times as fast, with its own rate and times (opening it at `rate=fs*4` would mislabel it); `pysdrlib play --speed 4` does
the same.

## Transmitting into a file

```python
--8<-- "examples/files.py:tx"
```

With `path` too, it plays a recording and records what is transmitted at once: a loopback for testing a transmitter.

## `pysdrlib play`

```
pysdrlib play capture.sigmf                         what it is, then its power second by second as it plays
pysdrlib play capture.cfile -f cf32 --rate 2e6 --freq 100e6 --loop
pysdrlib play capture.sigmf --info                  just what it is: format, length, rate, captures, annotations
pysdrlib play capture.sigmf --serve tcp://0.0.0.0:5555 --loop    host it: clients watch (or claim) device file-0
```

`--fast` plays as fast as it can be read, and `--interval S` sets how often a line is printed. Serving needs pyzmq.

## Weak signals in integer formats

`FileSink("weak.sigmf", "ci8", digital_gain=50, ...)` stores the samples multiplied by 50, so a weak signal uses
more than a few of the format's levels. The factor is kept in the metadata (`pysdrlib:gain`), and
`File("weak.sigmf")` and replay divide it out. Other SigMF readers see the multiplied values. Raise the
radio's gain first: this one can't recover what the radio didn't resolve.

## Recording from Python

`record(..., channel=(0, 1))` writes a file per channel (`cap-ch0.sigmf`, `cap-ch1.sigmf`), received together; `names=("H", "V")` names them `cap-H.sigmf` and `cap-V.sigmf`. Writing
your own, `FileSink.missing(n)` records `n` lost samples where you have no `RxMeta` to say so.

`pysdrlib.record` is what the command below runs, on any opened and configured device:

```python
done = pysdrlib.record(sdr, "capture.sigmf", "ci8", seconds=10, gain="auto", headroom_db=6,
                       extra={"myapp:site": "roof"})
```

See [`pysdrlib.recording`](../api/recording.md) for its stops and progress. `FileSink.annotate` marks samples with a
project's own notes, and
`description="..."` (on `record` and `FileSink`) says what the recording is, as SigMF's `core:description`
(`--description` on the command line).

## Keeping the last seconds

`PreRoll(seconds)` holds the last seconds of a stream in memory. When something happens, `start` writes what it held
to a new file, and what follows goes after it, so a recording made after an event still holds what came just before:

```python
pre = pysdrlib.PreRoll(2.0)
while True:
    x, meta = sdr.read(65536, meta=True)
    pre.feed(x, meta)
    if triggered(x):
        sink = pre.start("event.sigmf", context=sdr.get_rx_context(), mark="trigger")
        ...                         # sink.write(x, meta=meta) for what follows, then sink.close()
```

Each block is kept with its `RxMeta`, so the file is dated by its first sample and says where samples were lost.
`write(path)` saves what is held without letting go of it.

## Recording from the command line

```
pysdrlib record hackrf --freq 100e6 --rate 10e6 -t 5 -f ci8 -o capture.sigmf
pysdrlib record rtl_sdr --freq 100e6 --rate 2.4M -t 5 -o capture.cu8     # capture.cu8 and capture.cu8.sigmf-meta
pysdrlib record hackrf --freq 433.92e6 --rate 2e6 --gain auto --headroom 6 -t 10 -o capture.sigmf
```

Numbers take units, here and in `client` and `play`: `--freq 433.92M --rate 250k -n 1M -t 5min --size 2GB`. A recording
runs until Ctrl-C (or SIGTERM), or stops at the first of `-n`, `-t` and `--size` (the sample file's size) when given. Your own
programs can read them the same way, with [`pysdrlib.units`](../api/units.md).

`record` takes a driver name (`--serial` or `--label` picks a unit) or a [target](../api/devices.md), such as
`radiohost/hackrf-0`, `tcpiq://host:1234` or `udpiq://:5004`. A command of your own can take the same options and open the radio they
name, with [`pysdrlib.options`](../api/options.md).

A device a server already hosts (`radiohost/hackrf-0`) is recorded as it is set, without taking control of it if it is
receiving. `--freq`, `--rate`, `--gain` and `--set` take control to change what they name (refused if someone else has
it), and the device stays hosted afterwards. A type (`radiohost/hackrf`) is opened for the recording and closed after it.

`-c 0,1` records several channels, a file each, and `--antenna TX/RX,RX2` puts each on its antenna port (one name: all of them). `--gain` is a fraction of the gain range, decibels (`30dB`), `auto` or `auto-clip`: [`find_gain`](controls.md) measures
the signal present before recording starts, and sets the least gain with about the best SNR (`auto`) or the highest that
doesn't clip (`auto-clip`), keeping `--headroom` dB below clipping (6 where the signal comes and goes, else 0, unless
given). A burst that misses that measurement isn't seen. Every recording has its metadata beside it; `--no-sigmf` writes the samples alone.

While it records, a line on stderr shows the time, samples, size, progress, the newest block's peak level, and what
was clipped or lost. It shows on a terminal; `--status` writes it every 5 s elsewhere, and `--no-status` turns it off.

A radio of a server records with the same options:

```
pysdrlib client host rx hackrf --freq 100e6 --rate 10e6 -t 5 -f ci8 -o capture.sigmf
```

See [Remote radios](remote.md#command-line).
