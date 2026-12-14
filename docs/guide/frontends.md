# Antennas and converters

A *frontend* is what sits between a radio and the air: an antenna, an LNB, a downconverter, an upconverter with its
power amplifier. Describe each path as a chain, and programs ask for over-the-air frequencies while the radio tunes
the intermediate frequency. A server reads the chains from a file; the format's reference is
[`pysdrlib.remote.frontends`](../api/remote.md).

## On a server

```
pysdrlib server --lan --frontends frontends.json
```

The file is read when the server starts: restart it after a change. `pysdrlib client ADDRESS list` shows the chains of
each radio the server hosts.

```python
--8<-- "examples/frontends.py:server"
```

```python
--8<-- "examples/frontends.py:client"
```

## Several files

Antenna definitions get long, and are often the same on several machines. Keep them in files of their own:

```json
{
  "include": ["antennas/*.json"],
  "radio": [{"serial": "0123ABC", "chain": [{"antenna": "MYLPDA"}]}]
}
```

Names and `*` patterns are relative to the file that includes them, and an included file has the same keys (it can
include more). An antenna is defined once among them all. The first radio entry to match wins, the including file's
before the included ones'. The server still takes one file: `--frontends frontends.json`.

## Naming a radio

`"description": "BlackSDR B210"` in a radio's entry says what you call it. `list` shows it, a program reads it as
`sdr.caps.description`, and `label=` finds the radio by it (`open("host/", label="BlackSDR")`). An entry may hold a
description alone, without chains.

## Examples

This file describes a dual-polarization LNB with a transmit upconverter and HPA (on the simulated radio, which the
script above runs on), a whip on each of a B210's four ports and on a HackRF's one, by the names printed on them, and
an inverting C-band LNB on an RTL-SDR:

```json
--8<-- "examples/frontends.json"
```

The same in TOML, for one radio:

```toml
[[radio]]
driver = "hackrf"

[[radio.chain]]
direction = "rx"
lo = 9.75e9              # LNB LO [Hz]: the radio tunes RF - lo
lo_accuracy = 25e3
antenna = "ANT500"
name = "LNB"

[[radio.chain]]
direction = "tx"
lo = 1.968e9             # upconverter / HPA LO [Hz]
name = "13 cm upconverter + HPA"
```

## Ports

`ports` names a radio's connectors, so that each is described once and programs use the name printed on it.

| Key | Meaning |
| --- | --- |
| `channel` | The radio's channel it is on (default 0) |
| `rx` | The driver's antenna port it receives on, as `sdr.rx_antennas()` lists it; `true` on a radio with none to select; left out: it doesn't receive |
| `tx` | The same for transmit |

A chain whose `port` is one of these names goes with every direction the port has (give `direction` for one only), and
takes the port's channel and name. Programs, on this machine or a server's client, then say:

```python
sdr.start_rx(ports=("RX1", "TRX2"))        # selects the antennas and streams their channels, in this order
x = sdr.read(65536, port="RX1")            # or several: port=("RX1", "TRX2")
sdr.rx_ports                               # ("RX1", "TRX2")
```

`start_tx(ports=...)` and `tx_ports` are the transmit side. Ports of one channel can't stream together: the channel
receives on one connector at a time. Without a server, `sdr.set_ports({"RX1": Port(0, rx="RX2")})` names them
(`pysdrlib.base.caps.Port`).

## Which port a channel receives on

A program asks for a frequency, not an antenna. Where the chains say what is on each port, every `set_rx_freq` (and
`initialize`) selects, on that channel, the port whose chain is best there: one through which the radio can tune it at
all (a converter's reach, the antenna's `usable`), then the one whose antenna's `optimal` range covers the band the
sample rate spans, or comes nearest to it. A tie keeps the port selected. Each channel picks among its own ports (a chain
with a `channel`, or a named port, is that channel's alone), and a switch while receiving is an `"antenna"` `Event` in
`RxMeta.events`. Transmit does the same with `set_tx_freq`.

So a radio with a VHF antenna on one port and a UHF one on the other receives 145 MHz on the first and 433 MHz on the
second, with nothing asked of the program. A port selected by name (`set_rx_antenna("RX2")`, `start_rx(ports=...)`, the
file's `rx_antenna`) stays selected whatever the frequency, until `set_rx_antenna("auto")`. Nothing is switched on a radio
with one port, or where no chain names a port (nothing tells them apart).

## Your own antennas

`ANT500` is built in. Others go at the top of the file, and chains name them:

```json
"antenna": {"DISH80": {"kind": "dish", "size": [0.8, 0.8], "impedance": 50, "optimal": [[10.4e9, 12.75e9]]}}
```

`kind`: whip, dipole, biconical, lpda, yagi, dish, horn, discone, patch, helical, loop, or any text. `size` in metres,
`impedance` in ohms, `usable` and `optimal` as in a chain. `tx_optimal` takes the place of `optimal` on transmit chains,
for an antenna that receives well over more than it is matched for: `"optimal": [[75e6, 1e9]], "tx_optimal":
[[245e6, 265e6]]` (written out in full in JSON). Like `optimal` it is a preference: it doesn't stop a transmission.

## Receive order

Some radios return the channels of a stream in the wrong order. `"rx_order": [1, 0]` on the radio's entry (or
`sdr.set_rx_order([1, 0])`) corrects two swapped channels: entry `c` of the list is the channel the hardware is asked
for to get channel `c`'s samples. Only streams of two or more channels change, and gains, antennas and labels stay
with their channel. To see whether a radio needs it, receive both channels, lower one channel's gain and look at which
row drops. Transmit order isn't affected. A bladeRF
takes its channels in one order only, so it refuses one.

## What a chain says

| Key | Meaning |
| --- | --- |
| `direction` | `"rx"` (default) or `"tx"`. On a named port (see above): left out, each direction the port has |
| `channel` | The radio's channel it is on, from 0 (left out: any). Not with a named port, which says it |
| `port` | The port it is behind: one of the entry's `ports`, or where it has none, an antenna port as `sdr.rx_antennas()` / `sdr.tx_antennas()` list it (left out: any) |
| `lo` | The external LO [Hz]: an LNB's or downconverter's on receive, an upconverter's or HPA's on transmit. The radio tunes `RF - lo`. Left out: no conversion |
| `invert` | `true` when the LO is above the signal: the radio tunes `lo - RF` and the spectrum arrives mirrored |
| `lo_accuracy` | How well `lo` is known [Hz, a standard error] |
| `polarization` | `"H"`, `"V"`, `"RHCP"` or `"LHCP"` |
| `antenna` | An antenna by name: `ANT500`, or one defined under `antenna` in the file |
| `usable` | `[low, high]` pairs of over-the-air Hz it works at (left out: the antenna's) |
| `optimal` | Where it is best (left out: the antenna's, on `"tx"` its `tx_optimal` if it has one): of radios that fit a request, and of a radio's ports at a frequency, the better one is picked |
| `name` | Text to show for it |
| `gain_db` | Gain from the antenna to the radio's connector, negative for a loss: a number, or `[[Hz, dB], ...]` (interpolated) |
| `azimuth`, `elevation`, `height` | Where the antenna points [degrees] and is [m]. Only told |
| `notes` | Anything else. Only told |

A radio entry is picked by any of `driver`, `serial` and `label`, and the first entry that matches wins. Give a
`label` as part of the driver's name for the radio when clients open it by type: the longer label `list` shows for an
attached radio is only matched when a client picks it by `serial`, `label`, `need` or `want`.

## The radio itself

Beside its chains, a radio entry says what the server does when it opens the radio:

| Key | What the server does |
| --- | --- |
| `clock_source` | Selects the reference, as `set_clock_source` |
| `ppm`, `ppm_accuracy` | Corrects the reference's error, as `set_freq_correction` |
| `rx_antenna`, `tx_antenna` | Selects the antenna and keeps it whatever the frequency: a name, or a list of one per channel (left out: picked by frequency, above) |
| `settings` | Sets the driver's settings, `{name: value}` |
| `level` | Loads level calibrations measured beforehand (below) |
| `gain_table` | Loads what the gain settings really are, measured (below) |
| `bias_t` | Powers the antenna connector. Only set it when what is there takes DC |
| `tx` | `false`: the radio doesn't transmit. Clients see no transmit channels and `start_tx` is refused |

Clients that control the radio can change all of these but `tx`. A value the radio refuses fails the open, naming the
entry. `tx` holds for this server only, not for another program on the same machine.

These are only told to clients, as `sdr.caps.station`: `calibrated` (when and how), `notes`, `location`, and
`max_input_dbm` (the strongest signal the input should be given).

Each `level` point is what a level in the samples is at the radio's connector at one gain:

```json
"level": [{"freq": 433e6, "span": 20e6, "gain_db": 40, "offset_db": -52.5, "accuracy": 1}]
```

dBm = dBFS + `offset_db`, within `span` Hz centred on `freq`, with `gain_db` (the total, or `{stage: dB}`) in manual
gain mode. `channel` and `port` narrow a point further. `sdr.get_level_calibration()` returns the point that fits, and
nothing when none does. A calibration set with `set_level_calibration` wins while it holds. To get the level at the
antenna, give the chain a `gain_db` and read `get_rx_context().antenna_level_offset`.

A `gain_table` point says what a gain really is where the reported total is not exact:

```json
"gain_table": [{"freq": 433e6, "span": 20e6, "gain_db": 40, "error_db": -1.5}]
```

The radio does `gain_db` + `error_db` when `gain_db` is set, within `span` Hz of `freq` (`channel`, `port`, `accuracy`, `date` and
`temperature` as for `level`). Between the gains measured at the nearest frequency the error is interpolated, and past the ends it
is the end one. `sdr.get_rx_gain_actual_db()` and `get_rx_gain_error_db(gain=)` give it, while `get_rx_gain_db` still says what
was set. Over a program, `sdr.set_gain_table(points)` does the same.

## Checking a file

```
pysdrlib frontends check frontends.json
```

reads the file as the server would and lists which attached radios each entry matches. It opens no radio, so an antenna
or setting the radio lacks shows only when the server opens it. A running server logs a warning at startup for an entry
that matches nothing.

## Limits

- Driver names are not checked, nor are a chain's port and channel in an entry without `ports`: a misspelled one loads
  without an error. With `ports`, an unknown name is refused when the file is read, and a channel or antenna the radio
  lacks when the server opens it (the open fails, naming the entry).
- A port with no chain of its own, nor one for any port, has nothing between it and the air: no conversion, and no
  antenna said (an antenna directly on it still wants a chain, `{"port": "...", "antenna": "..."}`, to be picked by).
- Until a port is selected (by frequency or by name), the first matching chain is used, whatever port the radio powers
  up on: list the default port's chain first. Tuning selects one wherever chains name ports.
- Channels that share a synthesizer (`caps.shared["freq"]`, as a B210's two receive channels do) need the same `lo`.
  With different ones, the frequency reported for the other channel is wrong. This applies to receive and transmit on a
  radio with one synthesizer for both (a HackRF) too.

## Without a server

Chains, ports and the receive order are set on the device: `set_chains`, `set_ports`, `set_rx_order`. So are the rest
of a radio's entry: `set_description`, `set_station` (calibrated, notes, location, max_input_dbm), `set_level_table`,
`disable_tx`, `set_freq_correction`, `set_clock_source` and `set_bias_t`.

```python
--8<-- "examples/frontends.py:local"
```

## In recordings

`sdr.get_rx_context(channel)` carries the receive chain whole, and a SigMF recording keeps it
(see [Sample files](files.md#sigmf)). Transmit chains are in `sdr.get_chains()`.
