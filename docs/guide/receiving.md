# Receiving

Every radio has the same calls. The examples here run on the simulated radio (`"sim"`); put a driver name
(`"rtl_sdr"`, `"hackrf"`, `"b210"`...) or a `DeviceInfo` from `find()` in its place for real hardware.

## Find, open, read

```python
--8<-- "examples/quickstart.py:find"
```

```python
--8<-- "examples/quickstart.py:read"
```

A radio is a context manager: `with pysdrlib.open(...) as sdr:` closes it at the end of the block (and `close()` on one
already closed does nothing). `sdr.stream(n)` starts receiving for its block and stops after it:

```python
--8<-- "examples/quickstart.py:with"
```

- `pysdrlib.open` takes a driver name (`serial=` picks the unit), a `DeviceInfo`, a target string
  (`"hackrf@<serial>"`, `"radiohost/hackrf-0"`: see `pysdrlib.targets`), and returns the device opened.
- `pysdrlib.device("rtl_sdr", ...)` makes one without opening it; its arguments go to the class (`sdr.open()` next).
- `"uhd"` stands for whichever USRP is there (`b210`, `x310`, `x410`): `open("uhd")`, or `open("uhd", addr=...)` for
  one on a network. `pysdrlib ls` shows the radios attached.
- `pysdrlib.devices.ls()` lists the drivers, and `import pysdrlib.rtl_sdr` works as a static import.
- `find()` never builds a vendor library (`find(build=True)` does), probes no network unless given
  `addresses=[...]`, and lists the simulated radio only with `virtual=True`.

`discover()` lists radios here and on [servers](remote.md), each with a `target` string `open` takes:

```python
for r in pysdrlib.discover(servers=["radiohost"]):
    print(r.label, r.target, r.state)
```

`initialize` returns what is in effect (`get_rx_context()`): `sdr.initialize(freq=100e6, rate=2e6).rate`. A frequency
the radio can't tune raises `err.InvalidValue`; a rate or gain beyond it is held to it, which is what the context says.

## `read`: an exact count, and what happened

`read` and `stream` are the way to get samples. `get_samples()` is the low-level call under them: whatever has
arrived, any number, without waiting.

```python
--8<-- "examples/receiving.py:meta"
```

`RxMeta` ([reference](../api/stream.md)) says where the block is in the stream and what happened inside it: lost
samples (`gaps`), retunes (`events`), and the radio's own timestamp where it has one (UHD, a replayed recording).

A long read can say how far it is, and end early:

```python
x, meta = sdr.read(10_000_000, meta=True,
                   progress=lambda done, total, piece: print(done, total) or stop.is_set())   # True ends it there
```

`pysdrlib.record(sdr, path, stop=event)` ends a recording the same way, when the `threading.Event` is set.

`sdr.now()` is the time `start_tx(at=)` and `start_rx(at=)` take, now: the radio's clock where it has one that times
transmits, else the computer's, so `sdr.now() + 2` is two seconds ahead on any radio.

## Retuning

```python
--8<-- "examples/receiving.py:retune"
```

`flush=True` discards what was received before the change and the radio's settling time. Without it, a block can
straddle the retune: `m.events` says where.

## Rates the hardware can't make

Ask for any receive rate. Where the hardware can't make it (below its lowest, or between its discrete rates), the radio
runs at a whole multiple of it and pysdrlib's software DDC filters and decimates: 80% of the rate is flat, and 100 dB
down beyond it. The log says `software DDC from 20 MHz to 100 kHz`, `get_rx_sample_rate()` and `RxMeta` are at the rate
you set, and `sdr.caps.rx_rates` lists what can be asked (`caps.rates` is still what the hardware makes, and what
transmit uses). The USB link carries the hardware's rate, and the DDC takes a fraction of one core at it.

```python
sdr = pysdrlib.open("hackrf")
sdr.initialize(freq=100e6, rate=100e3)        # the HackRF at 2 MS/s or more, decimated to 100 kS/s

sdr = pysdrlib.open("hackrf", ddc=False)      # or sdr.ddc = False before the rate is set:
sdr.initialize(freq=100e6, rate=100e3)        # clamped to the hardware's lowest, with a warning
```

The RX-888 has no hardware rates: its DDC makes every one (10 kHz to 32 MHz), and `ddc` doesn't apply. Its DDC takes `ddc_bandwidth`, `ddc_rejection`, notches and the digital gain, but not `set_rx_offset` or taps (`err.NotSupported`).

### Controls the DDC gives you

```python
# Move the stream inside the radio's band, with no retune of the radio (no gap, no synthesizer wait)
sdr.set_rx_offset(300e3)                 # centred 300 kHz above the radio's tuning; get_rx_freq() follows
low, high = sdr.get_rx_offset_range()    # as far as the DDC's band allows at this rate

# More channels from the one radio: a DDC of its own each, with its own centre and rate
with sdr.open_rx_tap(offset=-1.2e6, rate=200e3) as fm:
    sdr.start_rx()
    x = fm.read(200_000, timeout=2)

# A strong signal at a known frequency, taken out before anything decimates it; and a software gain
sdr.add_rx_notch(162.55e6, width=10e3)
sdr.set_rx_digital_gain(6.0)

# The filter's shape: the share of the rate that is passband, and how far down the stopband is
sdr.ddc_bandwidth = 0.9                  # default 0.8 (0.5 to 0.92): wider is a longer, sharper filter
sdr.ddc_rejection = 80                   # default 100 dB (40 to 140): less is a shorter one
```

All of these work over a server too (`ddc`, `ddc_bandwidth` and `ddc_rejection` as properties of the remote device that set the radio's settings, the rest as calls). A tap there
is hosted as a device of its own, which other clients can attach to and read. What the DDC can't show, the converter's overload (a strong signal
outside the band it keeps), is counted before it: `RxMeta.overload` is its share of samples at full scale, and
`find_gain` stops at the gain where it clips.

### Keeping the LO out of the band

A radio that mixes straight to 0 Hz leaves its LO's leakage and a DC offset, with a skirt a few kHz wide, at the centre
of what you receive. `set_rx_lo_offset` tunes the radio away from your frequency and brings the stream back with the DDC:

```python
sdr.initialize(freq=100e6, rate=2.4e6)
sdr.set_rx_lo_offset(1.5e6)    # more than half the rate: the radio tunes 98.5 MHz, out of the band you receive
```

Your frequency and rate stay as they were, through later retunes and rate changes. The hardware has to run at least
2.5 times (the offset plus half your rate), so a rate near the radio's top leaves no room (`err.InvalidValue`). It
costs the USB bandwidth and CPU of that faster rate, and an image of whatever is on the far side of the LO is rejected
only as well as the radio's I/Q balance allows. Radios without the software DDC (the RX-888, which has no such LO) say
`err.NotSupported`.

## The newest samples

`read(n, latest=True)` skips what is queued and returns the newest block at the current settings (for a display).
`flush()` discards what is waiting. `read_into(buffer)` reads into your own array, without allocating.

## Lost samples and stalls

Samples are lost when Python doesn't read often enough, or when the radio delivers fewer than its rate requires.
Either way they show as gaps, so indices stay true:

```python
--8<-- "examples/receiving.py:drops"
```

Hardware devices also watch their own stream each time you read. A stream that stops delivering raises:

```python
--8<-- "examples/receiving.py:stalls"
```

Anything still buffered when a stall is detected is returned first.

To be told instead of checking each block, `sdr.on_event(callback)` calls it with an `RxEvent` for a loss, an overload, a
stall (before the exception) and a lock lost or regained (`unlocked`, `locked`). It runs in the thread that called `read`,
so there is nothing to synchronise. `sdr.events` keeps the newest hundred to poll, and an `RxGroup` forwards its radios'
events with `radio` set.

```python
--8<-- "examples/events.py:events"
```

The same listener hears a transmit stream's `underrun` and `tx_stall`. Events are found while reading or writing, so a program that does neither hears nothing. `RxMeta.events` carries the setting kinds with the samples too (`SETTING_KINDS`): a
program that reads them passes `kinds=` to skip them here.

## Reading on one gain

While the gain follows the signal (`track`, a search, another program's change) a block is received at more than one gain.
`read(n, meta=True, at_gain=g)` puts it on `g`: each stretch is scaled by what its gain was against `g`, and `RxMeta.gain_db`
says `g`. Every block read with `meta=True` has `gain_start_db` and `gain_end_db`, the total gain at its first and last
sample as the reads followed it, also across samples a `latest` read skipped. To keep the samples as received too (clip and
peak detection, a recording), read normally and scale a copy: `sdr.put_on_gain(x, meta, g)`. `actual=True` scales by the gains
the radio really has, from [`set_gain_table`](frontends.md#the-radio-itself), where `get_rx_gain_db` says what was set. An
`RxGroup` takes `read(at_gain=g)` too (one number, or one per radio) and `tune(freq=, rate=)`, which stops, sets and starts
all its radios together and puts the others back if one refuses.

A tune made with `tune_rx` (flush) just before `start_rx` has the rest of its settling (`caps.retune_settle`) skipped from the
start of the stream, as one made while receiving does, so there is no sleep to add after `start_rx`.

## What this radio can do

`pysdrlib.has("tune_rx")` says the library has a call, `has("read.at_gain")` a keyword of one and `has("RxMeta.clip")` a field:
a program that runs on more than one release checks it where it would otherwise pin a version. It says nothing of the radio:
`sdr.can("pan")` and `sdr.abilities()` do ("rx", "tx", "retune", "pan", "lo_offset", "tracking", "timed_tx", "hardware_time"...).

## Two radios, one start

`RxGroup` starts radios on a shared clock at one instant and reads them aligned. Each block keeps its own gaps, and
`ok` says whether they still cover the same instants. It refuses real hardware unless `allow_hardware=True`, so a test
on simulated radios in an air never touches a radio on the bench.

```python
--8<-- "examples/group.py:group"
```

## Streams and sweeps

A sweep that goes on (`repeat=True`) holds its gain from tile to tile with `keep=True`: a tile that clips has the gain
stepped down (3 dB) and is read again, and every few tiles one step up is tried and kept unless that clips. With `gain="auto"`
a tile that clips is read again at a lower gain too.

```python
--8<-- "examples/receiving.py:stream"
```

```python
--8<-- "examples/receiving.py:sweep"
```

A sweep retunes with `flush=True` at each step, so every block is all at its frequency. `offset` moves the DC
spike off the middle of each step; `skip` discards more samples after each retune.

Whole script: [`examples/receiving.py`](https://github.com/Anonoei/pysdrlib/blob/main/examples/receiving.py).
Next: [controls and channels](controls.md).

- `stream(n, stop=event)`: the loop ends soon after the `threading.Event` is set, also while a block is still arriving.
- `stream(n, cut=True)`: a block ends where the frequency or rate changed, so each has one of each.
- A stream of a replayed recording ends with it, after a shorter last block.
- `sweep(..., gain="auto")` finds the gain at each step (or give a fraction or `units.dB`); with `meta=True`,
  `RxMeta.gain_db` says what each step was received at.
