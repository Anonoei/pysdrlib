# Transmitting

!!! warning
    Transmitting is a real RF emission: use a load, or an antenna you are licensed to use, and start at the lowest gain.
    Even zeros can leak a weak carrier from the radio's LO.

Radios with `caps.channels["tx"] > 0` take `complex64` at full scale ±1:

```python
--8<-- "examples/transmitting.py:basic"
```

`write` blocks while the transmit queue is full. If it runs dry the radio sends silence and counts an underrun
(`get_tx_stats()`). With a `timeout` it returns how many samples were queued:

```python
--8<-- "examples/transmitting.py:timeout"
```

A queue that stops moving raises `err.StreamStalled` (`err.Lost`: the radio is gone).

## Stopping

`stop_tx()` stops at once, dropping what is queued and not yet sent: up to a quarter of a second of it, more over a
server. `close()` does the same. `stop_tx(drain=True)` first waits until everything written has been transmitted, so use
it to end a burst or a file.

A write goes out after what is queued ahead of it. Keep writing without a pause and that is the whole queue, a quarter of
a second or more: a change of frequency or gain takes effect before samples written earlier have gone out. To have it
land after them, give `set_tx_freq`, `set_tx_gain` or `set_tx_gain_db` `after_queued=True`: they wait, as
`stop_tx(drain=True)` does, until what was written has been transmitted (a pause at that moment, which a
program that must not pause avoids by timing its writes).

A frequency or sample rate the transmitter can't make raises `err.InvalidValue`: it never transmits somewhere else, or
at another speed. There is no DDC on transmit, so `caps.rates` (not `caps.rx_rates`) is what it takes: on a radio with
one clock, receiving at a rate the DDC made leaves the transmitter at the hardware's (`get_tx_sample_rate()`).

## Channels and controls

`start_tx(channels=(0, 1))` takes a `(2, n)` array, sent sample for sample together.
`start_tx(ports="TRX1")` selects a [named port](frontends.md#ports). Controls mirror receive: `set_tx_freq`,
`set_tx_sample_rate`, `set_tx_gain`, `set_tx_gain_db`, `set_tx_antenna`, `set_tx_bandwidth` ([Controls](controls.md)).

## Calibrating the transmitter

A radio whose transmitter has a calibration (`caps.tx_calibration`: a B2xx) runs it only when asked, because a calibration
puts a short carrier pulse on the air, which nothing asked for at a stream start or a tune. Until then its I/Q balance and
LO leakage are as the chip was reset. For a transmission whose spectral purity matters, call `calibrate_tx()` after
`set_tx_freq` (and after a retune of 100 MHz or more); it raises `err.NotSupported` on a radio without one.

To have it done for you, `sdr.set_tx_quality("clean")` calibrates at the first `start_tx` at a frequency 100 MHz or more from the last calibration. That start puts the calibration's carrier pulse on the air, which the default, `"quiet"`, never does. `sdr.status()` says when it was last calibrated (`tx_calibrated`), what the clock is locked to, and the rest of how the radio is kept.

## At a time

A radio with a clock (`caps.timed_tx`: a USRP, and a simulated radio in an air) starts transmitting at a time of it:
`start_tx(at=t)` after `start_rx(at=t0)`, then write the burst, then `stop_tx(drain=True)`. See
[Sensors and the radio's clock](controls.md#sensors-and-the-radios-clock).

Start by a received block's time: `sdr.sample_time(meta, offset)` gives when a sample arrived in the clock `start_tx(at=)` takes (the
radio's where it has one, else the computer's `time.time()`, which is not `RxMeta.time`'s `time.monotonic()`), so
`sdr.start_tx(at=sdr.sample_time(meta) + 0.05)` replies 50 ms after it. A start already past raises `err.Late` (an `InvalidValue`,
with `.at` and `.now`). `sdr.write_burst(samples, at=None)` is one burst whole: start, write, `stop_tx(drain=True)`.
`stimulate(burst)` transmits one and receives what comes back, started at a time of the clock; over a server it allows for the
round trip.

## While receiving

| Radio | |
| --- | --- |
| HackRF | Half-duplex: the other direction raises `err.Busy` |
| USRP B210 | Full duplex, with [limits](../api/uhd.md) on channel combinations and rates |
| bladeRF | Full duplex, one sample rate for both |

Without a radio, transmit into a [file](files.md#transmitting-into-a-file) or the [simulator](simulating.md). A
[remote radio](remote.md) transmits the same way when you control it. Each radio's page says what has been measured.

## Several radios at one time

`TxGroup([a, b])` is `RxGroup` for transmitting: `start()` puts the radios on one time and calls `start_tx(at=T)` on each,
`write([x_a, x_b])` queues each radio's samples, and `stop(drain=True)` sends them and stops. It transmits only what you
write, refuses real hardware unless `allow_hardware=True`, and needs `caps.timed_tx` on every radio.
