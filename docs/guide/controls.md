# Controls and channels

Every device describes itself in `sdr.caps`, and the same calls work on all of them. A control a device doesn't
have raises `err.NotSupported`.

## What a radio can do

`pysdrlib.capabilities("<driver>")` or `("radiohost/<driver>-0")` says without opening it. An open one:

```python
--8<-- "examples/controls.py:caps"
```

`Capabilities` ([reference](../api/caps.md)) is what the driver declares, refined once the device is open for the
unit attached (a tuner's real gain table, the rates its firmware offers). It also has what would otherwise take knowing
the radio:

| Field | Says |
| --- | --- |
| `full_duplex` | whether it receives and transmits at once |
| `max_rate(channels)` | the highest receive rate to count on with that many channels streaming |
| `gain_follows_freq` | the gain ranges are those at the frequency it is tuned to: ask again after a retune |
| `hardware_time`, `timed_start` | it has a clock (`get_time`, `set_time`), and can start receiving at a time of it |
| `timed_tx`, `tx_rx_latency` | it can start transmitting at a time of its clock (`start_tx(at=)`); the seconds from a sample leaving to it being received, once measured (`tx_rx_latency_measured`) |
| `loss_detection` | what a program sees of lost samples: "none", "rate_only", "partial" or "complete" (every gap in `RxMeta.gaps`) |
| `sensors` | the standard readings it has, under the names `sensors()` gives every radio |

`get_rx_antenna()` and `get_rx_bandwidth()` also say what the radio chose on its own, where it can tell.

## Gain

```python
--8<-- "examples/controls.py:gain"
```

There are three ways to set gain, and they're meant for different code:

- **`set_rx_gain(fraction)`** is the portable call. 0.5 is the middle of *this* radio's range, whatever the
  radio. 40 dB is most of one radio's range and a third of another's, so code that should run on more than one kind
  of radio uses the fraction. A value outside 0-1 raises rather than being clamped: it is nearly always decibels
  given to the wrong call.
- **`set_rx_gain(units.dB(30))`** (`from pysdrlib import units`) sets a total in dB, which the device splits across
  its stages, **`set_rx_gain("auto")`** measures and sets the least gain with about the best SNR
  ([below](#gain-for-snr)), and **`"auto-clip"`** the highest gain that doesn't clip. `initialize`, `record` and
  `set_tx_gain` take the same values (no "auto" to transmit). `set_rx_gain` returns what is in effect in the same terms:
  a `units.dB` for a `units.dB` (`float()` gives the number), else a fraction.
- **`set_rx_gain_db(db, "...")`** sets one stage, by the device's own names (`rx_gain_stages()`). Each
  driver also keeps its own per-stage setters (`set_rx_lna_gain`, `set_rx_vga_gain`...) alongside the generic ones.

A look clips when more than 0.01% of its samples do (`max_clip`), or when 8 samples within 64 do: a burst, however long
the look. So a burst under 8 samples passes as clean, whatever the goal, and strong impulsive noise of 8 samples or more
lowers the gain (a `max_clip` of 0.125 or more tolerates it).

Where the signal comes and goes (its loudest 256 samples 6 dB or more over its quiet ones), every search stays 6 dB
under the highest gain that didn't clip, as a later burst may be stronger than any seen: `"auto"`, `"auto-clip"`,
tracking and `find_gain`. `headroom_db` says how far instead, and `headroom_db=0` gets the highest there is.

`find_gain` itself sets the highest gain that doesn't clip unless given `goal="snr"` (`capture=n` also returns `n` samples received at it). For a
bursty signal, `count` has to span a burst:

```python
--8<-- "examples/controls.py:find-gain"
```

### Gain for SNR

The most gain that doesn't clip is rarely the best gain. Each dB of gain improves SNR only while noise from after the
gain (the ADC's, the baseband's) is what limits it. Past the *knee*, where the antenna's and front end's noise takes
over, that noise grows with the signal and SNR stays where it is. Meanwhile more gain keeps growing:

- third-order intermodulation, 3 dB for every dB: the spurs that appear as the gain goes up
- compression in the front end, which happens before the ADC clips and which the clip test can't see
- LO leakage that comes back in through the front end

`find_gain(goal="snr")` (what `set_rx_gain("auto")` and `--gain auto` run) measures the noise floor at several
gains below the one that clips, fits the knee, and takes the least gain 6 dB past it (`knee_margin_db`), which is
within about 1 dB of the best SNR. Then it steps down, by at most 12 dB, while anything in the spectrum grows faster
than the gain (distortion) or the strong signals grow more slowly than it (compression: a front end that compresses
saturates short of full scale, so it never clips). `report=True` says what it found:

```python
--8<-- "examples/controls.py:find-gain-snr"
```

Where strong signals are present, their own SNR checks the knee. In a band full of signals (FM broadcast), the
floor the knee is fitted to is partly signal, so the knee comes too early: if the strongest signals' SNR still grows
past it, the gain goes up to where it stops growing (fitted over the gains measured, as one read's SNR moves a dB or
two). On a radio with several gain stages (the HackRF's RF amplifier,
LNA and VGA), the splits of the chosen gain between them are compared, and the one with the least noise for that
gain is kept, if it beats the radio's own split by more than 0.5 dB, twice. Each split's gain is the one the strong
signals show, as a stage gives more or less than it says (the HackRF's 11 dB amplifier about 14). Gain nearer the antenna lowers the noise figure,
but where the antenna's own noise dominates (a busy band) it buys nothing, and there the radio's own, more linear,
split stays. `report.stages_db` is the split set; a later `set_rx_gain` puts the radio's own split back.

Gain doesn't remove DC offset or LO leakage. The search leaves the bins at DC out, and `report.dc_db` says how strong
they are. Remove them with `dc_correction`, the radio's own correction (UHD's `dc_offset_auto`), or move them out of the
band with [`set_rx_lo_offset`](receiving.md#keeping-the-lo-out-of-the-band) (a sweep: `sweep(offset=)`). Fixed spurs of the radio's own (clocks) don't grow with gain, so
the distortion test passes over them. The floor is the median bin of the quiet stretches of each read, so bursts
don't raise it while there are gaps between them of about 320 samples or more (16 us at 20 MS/s). Where the floors along
the search's gains can't be of one signal, the bursts are longer than a look of `count` samples, and the search reads
them again with looks of 0.25 s (at most 4 Mi samples): it then takes seconds. Bursts longer than that, or traffic with
only shorter gaps, still read as the floor and get too little gain: give a longer `count`, or `"auto-clip"`. And a search
that happens to run wholly inside one long burst (it takes a second or so) sees a signal that is always there: about 1 start in
12 with 200 ms bursts every 300 ms.

The distortion test compares two pairs of reads, so a burst isn't taken for distortion. A signal
that is always there and fills more than half the band reads as the floor. The search allows for that: a floor that
stops rising at the top of the gains is compression and caps the gain, and where the floor rises with the gain from
the least gain up (a knee below every gain measured), it takes at least 12 dB over the least, as a radio's noise
figure worsens at its least gains and a floor that is a signal doesn't show it. Spurs of the radio's own (they don't
grow with the gain) are listed in `report.spurs_hz`.

Measured against the SNR of a real signal, locked and measured with RPPS (the PSS of an LTE cell, 2026-12-08): on a
B210 the SNR goal set 22-30 dB where the clip goal set 55-65, for the same SNR within 0.6 dB; on an RTL-SDR 3-14 dB
against 21-28, within 0.6 dB.

On a HackRF, against a grid of its three stages' settings, by the SNR of the weak signals in five bands (98-885 MHz,
2026-12-11): the SNR goal came within 1.8 dB of the best setting, and the clip goal, which leaves the amplifier off, as
far as 9.5 dB short.

`sweep(gain="auto")` (or `"auto-clip"`; `find={"max_clip": 0.01, "headroom_db": 3}` gives each step's `find_gain` its options) starts each step's search from the gain the last one found (`find_gain(near=)`):
two or three reads where the gain hasn't moved, instead of a bisection from the most gain.

### Keeping the gain right while receiving

`set_rx_gain_mode("track")` keeps the gain `"auto"` would set up to date while you read, and `"track-clip"` the one
`"auto-clip"` would. Every
receiver with gain stages has both modes. The gain is searched again between two reads:

- at once when receiving starts and when the channel is retuned;
- at once when a read clips (at most every half second), or the converter overloads out of sight, through a DDC
  (`RxMeta.overload`);
- when the noise floor moves 6 dB from where it was after the last search and stays there for 2 s (at most every 5 s).

A search after clipping may miss the burst that clipped, so the gain then stays 6 dB below the one that did, until a
retune, a floor move, or the mode is set again.

The search reads samples of its own, so the next read starts later (its `RxMeta.index` jumps) and carries the gain
change in its events. The radio's own AGC is off while tracking, and `set_rx_gain_mode("manual")` stops it. Over a
server, the client tracks: the server's radio is set to "manual". The thresholds are in `settings.track`.

A search looks at 65,536 samples at a time, which at a few MS/s is milliseconds and can miss a bursty signal.
`set_rx_gain_mode("track-clip", seconds=0.1, headroom_db=6)` makes each look 0.1 s and stays 6 dB below the gain found, as
`find_gain`'s `count` and `headroom_db` do.

```python
sdr.set_rx_gain_mode("track")
sdr.start_rx()
for block in sdr.stream(65536):   # searched after the first block, then when needed
    ...
```

A program that knows where its signal is and where there is none asks for the gain between them:

```python
sdr.find_gain(signal=(99.6e6, 99.9e6), empty=(100.3e6, 100.6e6))   # Hz over the air
```

The gain it sets is the least that is within 0.5 dB of the best SNR of the first band over the second, less the strongest
line in the empty band that shows at that gain and not at all the others (distortion, a spur). `set_rx_lo_offset("auto")`
puts the LO just outside the band received (0.6 of the rate off); `set_rx_sample_rate(rate, exact=True)` raises where the
radio can only make a rate near it.

## Antennas

```python
--8<-- "examples/controls.py:antennas"
```

`set_rx_antenna(name)` selects one and keeps it; `set_rx_antenna("auto")` goes back to the default, where each `set_rx_freq`
selects the port whose antenna is best at the frequency, as the chains describe them. For that, and for named
connectors, LNBs and converters, see [Antennas and converters](frontends.md#which-port-a-channel-receives-on).

## Clock, calibration and bias tee

```python
--8<-- "examples/controls.py:reference"
```

```python
--8<-- "examples/controls.py:level"
```

`get_rx_context()` gathers frequency, rate, gains, port, corrections and frontend, for a
[recording](files.md#sigmf) to keep.

Bias tee (DC power on the antenna port; check your equipment takes it):

```python
--8<-- "examples/controls.py:power"
```

## Sensors and the radio's clock

`sdr.sensors()` is what the radio measures of itself ({} on one that measures nothing), and always under the same names where it has them: `ref_locked`, `lo_locked`, `temperature` (°C), `clock_source`. A radio with a clock
(`caps.hardware_time`: a USRP, the simulator) answers `get_time` and `set_time`, stamps blocks with it
(`RxMeta.hw_time`), and, with `caps.timed_start`, starts receiving at a time:

```python
--8<-- "examples/controls.py:time"
```

`start_tx(at=)` starts a transmit stream at a time of that clock (`caps.timed_tx`): start receiving at an earlier time,
write the burst before the time, and `stop_tx(drain=True)` sends it whole. With the transmitter cabled to the receiver,
`measure_tx_rx_latency()` finds how long a sample takes from one to the other and keeps it in `caps.tx_rx_latency`. **It
transmits**: choose a frequency you may use and a low gain. On the simulator, one in an
[air](simulating.md) hears itself, so it runs with no radio.

A radio with no clock starts by the computer's, early by what its start takes. `pysdrlib calibrate latency rx RADIO` measures that
for a receive start, and `latency tx` (with a radio that has a clock to see the burst by, its transmitter heard by its receiver)
for a transmit start by the computer's clock; `--save frontends.json` puts the figure in the radio's entry
(`rx_start_latency`, `tx_start_latency`), so a server starts every stream as exactly as the one after it. `pysdrlib calibrate tx RADIO`
calibrates a transmitter (`calibrate_tx`).

Radios that share a reference and a PPS (`set_clock_source("external")`, the `time_source` setting) and are given the same
time with `set_time(0.0, at_pps=True)` receive the same instants after `start_rx(at=...)`.

## Everything else

```python
--8<-- "examples/controls.py:other"
```

```python
--8<-- "examples/controls.py:strict"
```

Each control that differs between receiving and transmitting has a call for each direction: `set_rx_freq` /
`set_tx_freq`, `set_rx_gain` / `set_tx_gain`, `set_rx_bandwidth` / `set_tx_bandwidth`, `set_rx_antenna` /
`set_tx_antenna`... Each takes `channel=0`. `sdr.rx_antennas()` and `sdr.clock_sources()` list what a device has.

A program with a controls panel builds it from `pysdrlib.controls`: `controls(sdr)` lists every receive control the
radio has (gain, its stages, gain mode, filter, reference error, clock, its own settings, DC correction), each with its
kind, range and value now, and `apply(sdr, key, text)` sets one from what was typed ("30dB", "1.5M", "on"):

```python
for c in pysdrlib.controls.controls(sdr):
    print(c.key, c.label, c.kind, pysdrlib.controls.show(c.value), c.unit)
pysdrlib.controls.apply(sdr, "set:bias_t", "on")
```

A radio behind a converter whose LO is above the signal (`invert` in a [frontends](frontends.md) chain) delivers a
mirrored spectrum: `sdr.get_rx_inverted()` says so, and `sdr.spectrum_inversion = True` has `read` put it right (the
receive context, and so a recording, says it was).

## Channels

A device with several channels (`sdr.caps.channels`, e.g. a B210's 2 RX and 2 TX) streams any of them together:

```python
--8<-- "examples/channels.py:channels"
```

`caps.shared` says what one setting changes: `"freq": "direction"` means the channels of a direction share one
synthesizer, so retuning one retunes the others. Samples the hardware lost before they reached pysdrlib (an overflow)
show as gaps on every channel alike, so the channels stay aligned.

## Transmitting

See [Transmitting](transmitting.md).

The method reference for all of this is [`pysdrlib.base.device`](../api/device.md).
