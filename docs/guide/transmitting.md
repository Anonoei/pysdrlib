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

A frequency or sample rate the transmitter can't make raises `err.InvalidValue`: it never transmits somewhere else, or
at another speed. There is no DDC on transmit, so `caps.rates` (not `caps.rx_rates`) is what it takes: on a radio with
one clock, receiving at a rate the DDC made leaves the transmitter at the hardware's (`get_tx_sample_rate()`).

## Channels and controls

`start_tx(channels=(0, 1))` takes a `(2, n)` array, sent sample for sample together.
`start_tx(ports="TRX1")` selects a [named port](frontends.md#ports). Controls mirror receive: `set_tx_freq`,
`set_tx_sample_rate`, `set_tx_gain`, `set_tx_gain_db`, `set_tx_antenna`, `set_tx_bandwidth` ([Controls](controls.md)).

## While receiving

| Radio | |
| --- | --- |
| HackRF | Half-duplex: the other direction raises `err.Busy` |
| USRP B210 | Full duplex, with [limits](../api/uhd.md) on channel combinations and rates |
| bladeRF | Full duplex, one sample rate for both |

Without a radio, transmit into a [file](files.md#transmitting-into-a-file) or the [simulator](simulating.md). A
[remote radio](remote.md) transmits the same way when you control it. Each radio's page says what has been measured.
